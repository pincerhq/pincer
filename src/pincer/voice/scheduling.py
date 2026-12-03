"""
Appointment scheduling workflow (Sprint 6) — the DACH SMB business feature.

Command (any channel) → free/busy → 2-3 candidate slots → outbound call that
negotiates ONLY within those candidates → verbal VERIFY → machine-parsed
[APPOINTMENT_CONFIRMED:<ISO>] token → post-call executor writes the Google
Calendar event (attendees invited, idempotent) → honest report.

Enforcement layers for "never commit outside the computed slots":
  1. Prompt: APPOINTMENT_NEGOTIATION_RULES (per language pack) lists the only
     allowed slots and the defer phrasing for counter-proposals.
  2. Code: `process_appointment_response` validates the confirmation token
     against the candidate list — an out-of-list confirmation is stripped and
     replaced with the spoken deferral line, so the commitment is never heard.

The registry (call_sid → AppointmentTask) is in-process, like the
status_notify tracking it rides along with; a restart drops pending retries
together with their context (documented limitation, consistent by design).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from pincer.integrations.google.calendar_conflicts import CONFLICT_MARKER, UNCHECKED_MARKER, listed_conflicts
from pincer.observability.bookings import BookingResult
from pincer.voice.localtime import get_voice_timezone
from pincer.voice.outbound import CallRouting

if TYPE_CHECKING:
    from collections.abc import Callable

    from pincer.tools.registry import ToolRegistry
    from pincer.voice.engine import CallState
    from pincer.voice.transcript import TranscriptLogger

logger = logging.getLogger(__name__)

MAX_CANDIDATES = 3
SLOT_GRID_MINUTES = 30  # candidate starts snap to :00 / :30
MIN_LEAD_MINUTES = 60  # never offer a slot starting sooner than this
CALENDAR_RETRY_DELAYS_S = (2.0, 5.0)  # executor: initial try + one retry per delay

APPOINTMENT_TOKEN_RE = re.compile(r"\[APPOINTMENT_CONFIRMED:\s*([0-9T:+\-. Zz]+?)\s*\]")

_MEET_KEYWORDS = {"meet", "google meet", "google_meet", "video"}

_WEEKDAYS = {
    "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
    "de": ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"],
}

_DAY_KEYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


# ── Task registry ────────────────────────────────────────────────────


@dataclass
class AppointmentTask:
    """One scheduling job, alive across dial attempts of the same job."""

    task_id: str
    user_id: str
    channel: str
    target_number: str
    contact_name: str
    topic: str
    timeframe: str
    duration_minutes: int
    language: str
    attendees: str = ""
    location_or_meet: str = ""
    candidates: list[str] = field(default_factory=list)  # canonical ISO (voice tz)
    status: str = "pending"  # pending | confirmed | out_of_candidates
    agreed_start: str = ""  # canonical ISO from candidates
    proposed_out_of_slot: str = ""  # raw callee counter-proposal we deferred on
    attempts: int = 0  # dial attempts so far (initial call = 1)
    calendar_event_link: str = ""
    # Sprint 13: the matter this booking belongs to. Set from the first dial
    # attempt onward, so every redial of the SAME task lands in the SAME
    # thread (§4.1) instead of starting a new one per attempt.
    thread_id: str = ""
    # Which surface asked for this booking (dashboard | chat | api); redials
    # are attributed to the scheduler.
    source: str = ""
    # Where every attempt reports back to (issue #303); names the first dial once it is placed.
    routing: CallRouting = field(default_factory=CallRouting)


_tasks: dict[str, AppointmentTask] = {}
_MAX_TRACKED = 200
_retry_tasks: set[asyncio.Task[None]] = set()


def register_appointment(call_sid: str, task: AppointmentTask) -> None:
    if not call_sid:
        return
    _tasks[call_sid] = task
    while len(_tasks) > _MAX_TRACKED:
        _tasks.pop(next(iter(_tasks)), None)


def get_appointment(call_sid: str) -> AppointmentTask | None:
    return _tasks.get(call_sid)


def clear_appointment(call_sid: str) -> AppointmentTask | None:
    return _tasks.pop(call_sid, None)


def _reset_for_tests() -> None:
    _tasks.clear()
    for pending in list(_retry_tasks):
        pending.cancel()
    _retry_tasks.clear()


# ── Config parsing ───────────────────────────────────────────────────


def parse_business_hours(value: str) -> tuple[time, time]:
    """'09:00-17:00' -> (time(9), time(17)); malformed input falls back."""
    try:
        start_s, end_s = str(value or "").strip().split("-")
        start_h, start_m = (int(p) for p in start_s.strip().split(":"))
        end_h, end_m = (int(p) for p in end_s.strip().split(":"))
        start, end = time(start_h, start_m), time(end_h, end_m)
        if start < end:
            return start, end
    except (ValueError, AttributeError):
        pass
    return time(9, 0), time(17, 0)


def parse_business_days(value: str) -> set[int]:
    """'mon,tue,fri' -> {0, 1, 4} (Monday=0); malformed input -> Mon-Fri."""
    days = {_DAY_KEYS[p.strip().lower()[:3]] for p in str(value or "").split(",") if p.strip().lower()[:3] in _DAY_KEYS}
    return days or {0, 1, 2, 3, 4}


def resolve_timeframe(timeframe: str, now: datetime) -> tuple[datetime, datetime]:
    """User timeframe -> (window_start, window_end), tz-aware in `now`'s zone.

    Supported: 'tomorrow', 'next_week' (next Mon-Sun), 'this_week',
    'YYYY-MM-DD/YYYY-MM-DD' ISO range. Anything else -> next 7 days.
    """
    tf = str(timeframe or "").strip().lower()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    if tf == "tomorrow":
        start = day_start + timedelta(days=1)
        return start, start + timedelta(days=1)
    if tf == "next_week":
        next_monday = day_start + timedelta(days=7 - day_start.weekday())
        return next_monday, next_monday + timedelta(days=7)
    if tf == "this_week":
        return now, day_start + timedelta(days=7 - day_start.weekday())
    if "/" in tf:
        try:
            start_s, end_s = tf.split("/", 1)
            start = datetime.fromisoformat(start_s.strip())
            end = datetime.fromisoformat(end_s.strip())
            if start.tzinfo is None:
                start = start.replace(tzinfo=now.tzinfo)
            if end.tzinfo is None:
                end = end.replace(tzinfo=now.tzinfo)
            # A date-only end means "through that day"
            if end.time() == time(0, 0):
                end += timedelta(days=1)
            if start < end:
                return max(start, now), end
        except ValueError:
            pass
    return now, day_start + timedelta(days=8)


# ── Free/busy + slot computation ─────────────────────────────────────

_BUSY_LINE_RE = re.compile(r"^\s*(\S+)\s*→\s*(\S+)\s*$")


def parse_freebusy_output(text: str) -> list[tuple[datetime, datetime]] | None:
    """Parse `google__check_freebusy` output into busy intervals.

    Returns None when the output matches neither the BUSY nor the FREE
    format (auth error, API error) — callers must treat None as "unknown",
    never as "free".
    """
    busy: list[tuple[datetime, datetime]] = []
    recognized = False
    for line in str(text or "").splitlines():
        if ": FREE" in line or ": BUSY at:" in line:
            recognized = True
            continue
        match = _BUSY_LINE_RE.match(line)
        if not match:
            continue
        try:
            start = datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
            end = datetime.fromisoformat(match.group(2).replace("Z", "+00:00"))
        except ValueError:
            continue
        if start.tzinfo is not None and end.tzinfo is not None and start < end:
            busy.append((start, end))
            recognized = True
    return busy if recognized else None


def compute_candidate_slots(
    busy: list[tuple[datetime, datetime]],
    window_start: datetime,
    window_end: datetime,
    *,
    duration_minutes: int,
    business_hours: tuple[time, time],
    business_days: set[int],
    buffer_minutes: int,
    now: datetime,
    max_candidates: int = MAX_CANDIDATES,
) -> list[datetime]:
    """Earliest-first free slots on the :00/:30 grid within business hours.

    A slot is free when [start - buffer, end + buffer) overlaps no busy
    interval. All datetimes must be tz-aware; day boundaries are computed in
    wall-clock time of the window's zone, so DST transitions keep 09:00 at
    09:00 local.
    """
    tz = window_start.tzinfo
    duration = timedelta(minutes=duration_minutes)
    buffer = timedelta(minutes=buffer_minutes)
    earliest = max(window_start, now + timedelta(minutes=MIN_LEAD_MINUTES))

    candidates: list[datetime] = []
    day = window_start.astimezone(tz).date()
    last_day = window_end.astimezone(tz).date()
    while day <= last_day and len(candidates) < max_candidates:
        if day.weekday() in business_days:
            slot = datetime.combine(day, business_hours[0], tzinfo=tz)
            day_end = datetime.combine(day, business_hours[1], tzinfo=tz)
            while slot + duration <= day_end and len(candidates) < max_candidates:
                slot_end = slot + duration
                if slot >= earliest and slot_end <= window_end:
                    padded_start, padded_end = slot - buffer, slot_end + buffer
                    if not any(b_start < padded_end and b_end > padded_start for b_start, b_end in busy):
                        candidates.append(slot)
                slot += timedelta(minutes=SLOT_GRID_MINUTES)
        day += timedelta(days=1)
    return candidates


def describe_day(dt: datetime, language: str = "en") -> str:
    """Readable day label: 'Dienstag, 25.08.2026'."""
    lang = "de" if str(language).lower().startswith("de") else "en"
    return f"{_WEEKDAYS[lang][dt.weekday()]}, {dt.strftime('%d.%m.%Y' if lang == 'de' else '%B %d, %Y')}"


def describe_slot(dt: datetime, language: str = "en") -> str:
    """Spoken/readable slot label: 'Dienstag, 25.08.2026 um 14:00 Uhr'."""
    day = describe_day(dt, language)
    if str(language).lower().startswith("de"):
        return f"{day} um {dt.strftime('%H:%M')} Uhr"
    return f"{day} at {dt.strftime('%H:%M')}"


# ── Call context (KNOWN FACTS + negotiation rules) ───────────────────


def build_call_context(call_sid: str, settings: Any, language: str) -> str:
    """The appointment block appended to the voice system prompt, entirely
    from the call-language pack. Empty for calls without a scheduling task."""
    task = _tasks.get(call_sid)
    if task is None or not task.candidates:
        return ""
    from pincer.voice.language import de_formality
    from pincer.voice.prompts import get_prompt

    lines = []
    for iso in task.candidates:
        dt = datetime.fromisoformat(iso)
        lines.append(f"- {iso} — {describe_slot(dt, language)}")
    template = str(get_prompt("APPOINTMENT_NEGOTIATION_RULES", language, de_formality(settings)) or "")
    return template.format(
        contact_name=task.contact_name or task.target_number,
        topic=task.topic,
        duration_minutes=task.duration_minutes,
        candidates="\n".join(lines),
    )


def process_appointment_response(
    response: str,
    state: CallState,
    settings: Any,
    transcript: TranscriptLogger | None = None,
) -> str:
    """Parse/validate the [APPOINTMENT_CONFIRMED:<ISO>] token in an agent
    response. Valid slot → recorded + token stripped. Out-of-candidates slot →
    the hard backstop: the confirmation is NOT spoken; the localized deferral
    line replaces it and the counter-proposal is recorded for the report."""
    task = _tasks.get(state.call_sid)
    if task is None:
        return response
    match = APPOINTMENT_TOKEN_RE.search(response)
    if match is None:
        return response

    from pincer.voice.language import de_formality
    from pincer.voice.prompts import get_prompt

    raw = match.group(1).strip()
    stripped = APPOINTMENT_TOKEN_RE.sub("", response).strip()
    tz = get_voice_timezone(settings)

    confirmed: str | None = None
    try:
        proposed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if proposed.tzinfo is None:
            proposed = proposed.replace(tzinfo=tz)
        for iso in task.candidates:
            if datetime.fromisoformat(iso) == proposed:
                confirmed = iso
                break
    except ValueError:
        pass

    if confirmed is not None:
        task.status = "confirmed"
        task.agreed_start = confirmed
        if transcript is not None:
            transcript.log_action(
                "appointment_confirmed",
                input_summary=task.topic,
                output_summary=confirmed,
                user_confirmed=True,
            )
        logger.info("Appointment confirmed [%s]: %s", state.call_sid, confirmed)
        return stripped or str(get_prompt("APPOINTMENT_CONFIRM_ACK", state.language, de_formality(settings)))

    # Out-of-candidates (or unparseable) confirmation: never speak it.
    task.status = "out_of_candidates"
    task.proposed_out_of_slot = raw
    if transcript is not None:
        transcript.log_action("appointment_deferred", input_summary=raw, output_summary="outside offered slots")
    logger.warning("Out-of-candidates confirmation blocked [%s]: %r", state.call_sid, raw)
    return str(get_prompt("APPOINTMENT_DEFER_LINE", state.language, de_formality(settings)))


# ── Tool entry point ─────────────────────────────────────────────────


async def schedule_appointment_call(
    tools: ToolRegistry,
    settings: Any,
    *,
    target_number: str,
    contact_name: str,
    topic: str,
    timeframe: str,
    duration_minutes: int = 30,
    language: str = "",
    attendees: str = "",
    location_or_meet: str = "",
    user_id: str = "",
    channel: str = "",
    thread_id: str = "",
    source: str = "",
    routing: CallRouting | None = None,
) -> str:
    """Full pre-call phase: free/busy → candidates → place the call.

    Returns a user-facing status string (tool contract, like make_phone_call:
    failures are 'Error: ...' strings, never raises)."""
    from pincer.voice.language import resolve_call_language
    from pincer.voice.localtime import voice_now

    lang = resolve_call_language(settings, language)
    report_lang = "de" if lang == "de" else "en"

    if "google__check_freebusy" not in tools.list_tools():
        return (
            "Error: Google Calendar is not connected — free slots cannot be computed. Run `pincer google setup` first."
        )

    # The briefing is validated here, before the free/busy round trip: a call
    # the agent cannot open with a task should fail on the user's screen, not
    # after we have queried their calendar.
    from pincer.voice.briefing import BriefingError, validate_task, validate_topic

    try:
        validate_topic(topic)
        validate_task(f"Schedule appointment with {contact_name or target_number}: {topic}")
    except BriefingError as e:
        return f"Error: {e}"

    duration_minutes = max(5, min(int(duration_minutes or 30), 480))
    now = voice_now(settings)
    window_start, window_end = resolve_timeframe(timeframe, now)

    calendar_id = str(getattr(settings, "scheduling_calendar_id", "") or "primary")
    try:
        freebusy_text = await tools.execute(
            "google__check_freebusy",
            {
                "emails": calendar_id,
                "time_min": window_start.isoformat(),
                "time_max": window_end.isoformat(),
            },
        )
    except Exception as e:
        logger.exception("Free/busy lookup failed")
        return f"Error: could not read the calendar free/busy data: {e}"

    busy = parse_freebusy_output(freebusy_text)
    if busy is None:
        # Unknown availability must never become "offer everything as free"
        return f"Error: unrecognized free/busy response from Google Calendar: {str(freebusy_text)[:200]}"

    candidates = compute_candidate_slots(
        busy,
        window_start,
        window_end,
        duration_minutes=duration_minutes,
        business_hours=parse_business_hours(getattr(settings, "business_hours", "")),
        business_days=parse_business_days(getattr(settings, "business_days", "")),
        buffer_minutes=int(getattr(settings, "slot_buffer_min", 15) or 0),
        now=now,
    )
    if not candidates:
        if report_lang == "de":
            return (
                "Error: Im gewünschten Zeitraum ist kein freier Slot verfügbar "
                f"({window_start:%d.%m.%Y} – {window_end:%d.%m.%Y}, Geschäftszeiten). "
                "Kein Anruf wurde gestartet — bitte anderen Zeitraum wählen oder Kalender freiräumen."
            )
        return (
            "Error: no free slot available in the requested timeframe "
            f"({window_start:%Y-%m-%d} – {window_end:%Y-%m-%d}, business hours). "
            "No call was placed — pick another timeframe or free up the calendar."
        )

    task = AppointmentTask(
        task_id=uuid.uuid4().hex,
        user_id=user_id or "unknown",
        channel=channel,
        target_number=target_number,
        contact_name=contact_name,
        topic=topic,
        timeframe=timeframe,
        duration_minutes=duration_minutes,
        language=lang,
        attendees=attendees,
        location_or_meet=location_or_meet,
        candidates=[c.isoformat() for c in candidates],
        thread_id=str(thread_id or "").strip(),
        source=str(source or "").strip(),
        routing=routing or CallRouting(),
    )
    result = await _place_call(task, settings)
    if result.startswith("Error"):
        return result

    slot_list = "; ".join(describe_slot(c, report_lang) for c in candidates)
    if report_lang == "de":
        return f"{result}\nTerminvorschläge für das Gespräch: {slot_list}. Ich melde mich mit dem Ergebnis."
    return f"{result}\nCandidate slots for the call: {slot_list}. I'll report back with the outcome."


async def _place_call(task: AppointmentTask, settings: Any) -> str:
    """One dial attempt through the validated make_phone_call path; registers
    the appointment context for the new call SID on success.

    Sprint 13 §4.1: the FIRST attempt opens the thread (kind `origin`, or
    `followup` when the user pointed this booking at an existing matter) and
    the thread id is remembered on the task, so every later redial attaches to
    it as a `retry` rather than fragmenting one booking across N threads.
    """
    from pincer.voice.briefing import SOURCE_CHAT, SOURCE_SCHEDULER
    from pincer.voice.outbound import CTX_CALL_KIND, make_phone_call, placed_call_sid
    from pincer.voice.threads import KIND_FOLLOWUP, KIND_ORIGIN, KIND_RETRY, get_thread_manager
    from pincer.voice.tool_policy import CALL_KIND_APPOINTMENT

    purpose = f"Schedule appointment with {task.contact_name or task.target_number}: {task.topic}"
    # A redial is placed by the scheduler, not by the user who is asleep.
    source = SOURCE_SCHEDULER if task.attempts >= 1 else (task.source or SOURCE_CHAT)
    kind = KIND_ORIGIN
    if task.thread_id:
        kind = KIND_RETRY if task.attempts >= 1 else KIND_FOLLOWUP
    subject = f"{task.topic} — {task.contact_name}".strip(" —") if task.contact_name else task.topic
    result = await make_phone_call(
        target_number=task.target_number,
        purpose=purpose,
        language=task.language,
        context={
            "user_id": task.user_id,
            "channel": task.channel,
            CTX_CALL_KIND: CALL_KIND_APPOINTMENT,
            **task.routing.as_fields(),
        },
        target_name=task.contact_name,
        thread_id=task.thread_id,
        thread_kind=kind,
        thread_subject=subject,
        source=source,
    )
    if result.startswith("Error"):
        return result
    task.attempts += 1
    call_sid = placed_call_sid(result)
    if call_sid:
        register_appointment(call_sid, task)
        if not task.routing.first_call_sid:
            task.routing = replace(task.routing, first_call_sid=call_sid)
        if not task.thread_id:
            with contextlib.suppress(Exception):
                task.thread_id = await get_thread_manager(settings).thread_for_call(call_sid)
    else:  # pragma: no cover — make_phone_call always reports the SID on success
        logger.error("Appointment call placed but no Call SID parsed — context not attached")
    return result


# ── Retry policy (voicemail / no-answer) ─────────────────────────────


def _slot_uk(slot: datetime) -> str:
    from pincer.voice.tool_speech import spoken_datetime

    return spoken_datetime(slot, "uk")


@dataclass(frozen=True)
class _RetryTexts:
    """The retry notices in one language."""

    retrying: str
    gave_up: str
    redial_failed: str
    redial_crashed: str
    redial_ended: str
    redial_unconfirmed: str
    slot: Callable[[datetime], str]


_RETRY_TEXTS = {
    "en": _RetryTexts(
        retrying="📞 {reason} — retrying in {delay} min (attempt {next_attempt}/{total}).",
        gave_up=(
            "📵 Could not reach {contact} after {attempts} attempt(s) ({reason}). "
            "Proposed slots were: {slots}. Want me to try again later?"
        ),
        redial_failed="⚠️ The retry call to {contact} failed: {error}",
        redial_crashed="⚠️ The retry call to {contact} was not placed because of an internal error.",
        redial_ended=(
            "📵 The retry call to {contact} ended before a conversation started{reason}. "
            "I won't try again automatically."
        ),
        redial_unconfirmed=(
            "⚠️ It is unclear whether the retry call to {contact} went through; the phone may have rung. "
            "No appointment was made, and I won't try again automatically."
        ),
        slot=lambda slot: describe_slot(slot, "en"),
    ),
    "de": _RetryTexts(
        retrying="📞 {reason} — neuer Versuch in {delay} Min (Versuch {next_attempt}/{total}).",
        gave_up=(
            "📵 {contact} war nach {attempts} Versuchen nicht erreichbar ({reason}). "
            "Vorgeschlagene Slots waren: {slots}. Soll ich es später erneut versuchen?"
        ),
        redial_failed="⚠️ Der erneute Anruf bei {contact} ist fehlgeschlagen: {error}",
        redial_crashed="⚠️ Der erneute Anruf bei {contact} wurde wegen eines internen Fehlers nicht gestartet.",
        redial_ended=(
            "📵 Der erneute Anruf bei {contact} endete, bevor ein Gespräch zustande kam{reason}. "
            "Ich versuche es nicht automatisch noch einmal."
        ),
        redial_unconfirmed=(
            "⚠️ Es ist unklar, ob der erneute Anruf bei {contact} zustande kam; das Telefon hat möglicherweise "
            "geklingelt. Es wurde kein Termin vereinbart, und ich versuche es nicht automatisch noch einmal."
        ),
        slot=lambda slot: describe_slot(slot, "de"),
    ),
    "uk": _RetryTexts(
        retrying="📞 {reason} — повторний дзвінок через {delay} хв (спроба {next_attempt}/{total}).",
        gave_up=(
            "📵 Не вдалося додзвонитися до {contact}, спроб: {attempts} ({reason}). "
            "Запропонований час: {slots}. Спробувати ще раз пізніше?"
        ),
        redial_failed="⚠️ Повторний дзвінок до {contact} не вдався: {error}",
        redial_crashed="⚠️ Повторний дзвінок до {contact} не здійснено через внутрішню помилку.",
        redial_ended=(
            "📵 Повторний дзвінок до {contact} завершився до початку розмови{reason}. "
            "Автоматично більше не телефонуватиму."
        ),
        redial_unconfirmed=(
            "⚠️ Невідомо, чи відбувся повторний дзвінок до {contact}: телефон міг дзвонити. "
            "Про зустріч не домовлено, автоматично більше не телефонуватиму."
        ),
        slot=_slot_uk,
    ),
}


def _retry_texts(task: AppointmentTask) -> _RetryTexts:
    """The notices in the call's language, as its report."""
    return _RETRY_TEXTS.get(task.language, _RETRY_TEXTS["en"])


def _failed_redial_notice(task: AppointmentTask, result: str) -> tuple[str, str]:
    """What to tell the user about a redial that became no tracked call.

    Args:
        task: The booking.
        result: The `make_phone_call` error, which is worded for the agent.

    Returns:
        The text and its outcome code.
    """
    from pincer.observability.failure_codes import NOT_CONNECTED_STATUS
    from pincer.voice.outbound import ended_dial_status, is_unconfirmed_dial
    from pincer.voice.outcome import not_connected_reason
    from pincer.voice.status_notify import OUTCOME_FAILED, outcome_code_for

    texts = _retry_texts(task)
    contact = task.contact_name or task.target_number
    if is_unconfirmed_dial(result):
        return texts.redial_unconfirmed.format(contact=contact), OUTCOME_FAILED
    if status := ended_dial_status(result):
        # `completed`: someone or something answered, and the unbriefed call was hung up. No reason to name.
        code = NOT_CONNECTED_STATUS.get(status)
        reason = f" ({not_connected_reason(code, task.language)})" if code else ""
        return texts.redial_ended.format(contact=contact, reason=reason), outcome_code_for(status, "unknown")
    error = result.removeprefix("Error: ").removeprefix("Error placing call: ")
    return texts.redial_failed.format(contact=contact, error=error), OUTCOME_FAILED


async def handle_call_not_connected(call_sid: str, reason: str, settings: Any) -> bool:
    """Hook for the Twilio /status terminal branches (voicemail, no-answer,
    busy, failed). Schedules a redial or sends the final failure report.
    Returns True when the call belonged to an appointment task."""
    from pincer.voice.status_notify import set_redial_at

    task = clear_appointment(call_sid)
    if task is None:
        return False

    texts = _retry_texts(task)
    contact = task.contact_name or task.target_number
    max_retries = int(getattr(settings, "voice_retry_attempts", 2) or 0)
    delay_min = int(getattr(settings, "voice_retry_delay_min", 30) or 30)

    if task.attempts <= max_retries:
        text = texts.retrying.format(
            reason=reason, delay=delay_min, next_attempt=task.attempts + 1, total=max_retries + 1
        )
        redial_at = datetime.now(UTC) + timedelta(minutes=delay_min)
        await set_redial_at(call_sid, redial_at)
        await _tell_with_report(task, call_sid, text)
        _schedule_redial(task, settings, delay_s=delay_min * 60.0)
        return True

    slots = "; ".join(texts.slot(datetime.fromisoformat(c)) for c in task.candidates)
    # Sprint 9: the retry policy is exhausted — this task is one unreachable
    # booking attempt, not N failed calls (keyed by task_id, so redials of the
    # same task never inflate the denominator).
    await _record_booking(settings, task, call_sid, BookingResult.UNREACHABLE, reason)
    gave_up = texts.gave_up.format(contact=contact, attempts=task.attempts, reason=reason, slots=slots)
    await _tell_with_report(task, call_sid, gave_up)
    return True


def _schedule_redial(task: AppointmentTask, settings: Any, delay_s: float) -> None:
    async def _redial() -> None:
        from pincer.voice.status_notify import OUTCOME_FAILED

        try:
            await asyncio.sleep(delay_s)
            result = await _place_call(task, settings)
            if not result.startswith("Error"):
                return
            text, outcome = _failed_redial_notice(task, result)
        except Exception as e:
            # make_phone_call raises only before the dial: no phone is ringing.
            logger.exception("Appointment redial raised [task=%s]", task.task_id)
            result = type(e).__name__
            text = _retry_texts(task).redial_crashed.format(contact=task.contact_name or task.target_number)
            outcome = OUTCOME_FAILED
        # The last report promised this attempt: its end is reported too.
        try:
            await _report_failed_redial(task, settings, text, outcome, detail=result)
        except Exception:
            logger.exception("Failed appointment redial not reported [task=%s]", task.task_id)

    retry = asyncio.create_task(_redial(), name=f"appointment-redial-{task.task_id}")
    _retry_tasks.add(retry)
    retry.add_done_callback(_retry_tasks.discard)


async def _record_booking(
    settings: Any,
    task: AppointmentTask,
    call_sid: str,
    result: BookingResult,
    detail: str = "",
) -> None:
    """Persist the booking SLI datapoint (Sprint 9, T9.1). Never raises."""
    from pincer.observability.bookings import record_booking_outcome

    with contextlib.suppress(Exception):
        await record_booking_outcome(
            settings,
            task_id=task.task_id,
            result=result,
            call_sid=call_sid,
            language=task.language,
            attempts=max(1, task.attempts),
            detail=detail,
        )


async def _tell_with_report(task: AppointmentTask, call_sid: str, text: str) -> None:
    """Say `text` in the attempt's final report, which follows right after and
    reaches the chat session and web chat too; on its own when none is coming."""
    from pincer.voice.status_notify import add_report_note

    if not await add_report_note(call_sid, text):
        await _notify_user(task, text)


def _failed_redial_ref(task: AppointmentTask) -> str:
    """What a redial that became no tracked call is reported under, in place of a Twilio SID."""
    return f"redial-{task.task_id}-{task.attempts + 1}"


async def _report_failed_redial(task: AppointmentTask, settings: Any, text: str, outcome: str, *, detail: str) -> None:
    """Report a redial that became no tracked call (refused, rejected, over or
    unconfirmed before it was bound), the way a placed one is: whoever waits for
    the attempt the last report announced learns that none is coming. Nobody was
    reached and the booking ends here, so its outcome is recorded too.

    Args:
        task: The booking.
        settings: The app settings.
        text: The report.
        outcome: Its outcome code.
        detail: Why it failed, for the booking statistics.
    """
    from pincer.voice import status_notify

    await _record_booking(settings, task, task.routing.first_call_sid, BookingResult.UNREACHABLE, detail)
    ref = _failed_redial_ref(task)
    status_notify.register_outbound_call(
        ref,
        task.user_id,
        channel=task.channel,
        target_number=task.target_number,
        language=task.language,
        target_name=task.contact_name,
        **task.routing.as_fields(),
    )
    await status_notify.finalize_report(ref, text, outcome)


async def _notify_user(task: AppointmentTask, text: str) -> None:
    from pincer.voice.status_notify import send_user_message

    with contextlib.suppress(Exception):
        await send_user_message(task.user_id, task.channel, text)


# ── Post-call executor (calendar write + report note) ────────────────


async def finalize_appointment(
    tools: ToolRegistry | None,
    settings: Any,
    task: AppointmentTask,
    call_sid: str,
    language: str,
) -> str:
    """Runs from the post-call pipeline for calls that carried a scheduling
    task and actually conversed. Returns a report note (may be empty).

    confirmed → idempotent google__create_event with attendees +
    sendUpdates=all (invitations) and retry; failure is reported honestly and
    NEVER claimed as success. out_of_candidates → deferral note."""
    lang = "de" if str(language).lower().startswith("de") else "en"
    contact = task.contact_name or task.target_number

    if task.status == "confirmed" and task.agreed_start:
        slot = describe_slot(datetime.fromisoformat(task.agreed_start), lang)
        if tools is None or "google__create_event" not in tools.list_tools():
            await _record_booking(settings, task, call_sid, BookingResult.CALENDAR_FAILED, "calendar not connected")
            if lang == "de":
                return (
                    f"⚠️ Der Termin wurde am Telefon bestätigt ({slot}), aber Google Calendar ist "
                    "nicht verbunden — bitte manuell eintragen."
                )
            return (
                f"⚠️ The appointment was confirmed on the call ({slot}), but Google Calendar is "
                "not connected — please add it manually."
            )
        try:
            result, refusal = await _write_calendar_event(tools, settings, task, call_sid)
        except Exception as e:
            logger.exception("Calendar write failed after verbal confirmation [%s]", call_sid)
            await _record_booking(settings, task, call_sid, BookingResult.CALENDAR_FAILED, str(e))
            if lang == "de":
                return (
                    f"⚠️ Der Termin wurde am Telefon bestätigt ({slot}), aber der Kalendereintrag ist "
                    f"fehlgeschlagen: {e}. Der Termin steht NICHT im Kalender. "
                    "➡️ Soll ich den Eintrag erneut versuchen? Antworte einfach mit Ja."
                )
            return (
                f"⚠️ The appointment was confirmed on the call ({slot}), but writing the calendar event "
                f"failed: {e}. The event is NOT in the calendar. "
                "➡️ Shall I retry creating it? Just reply yes."
            )
        await _record_booking(settings, task, call_sid, BookingResult.CONFIRMED, task.agreed_start)
        link_match = re.search(r"Link: (\S+)", result)
        link = link_match.group(1) if link_match else ""
        task.calendar_event_link = link
        invited = task.attendees.strip()
        if lang == "de":
            note = f"📅 Termin eingetragen: {slot} mit {contact}."
            if invited:
                note += f" Einladungen gesendet an: {invited}."
            if link:
                note += f"\n🔗 {link}"
            return note + _overlap_note(refusal, lang)
        note = f"📅 Event created: {slot} with {contact}."
        if invited:
            note += f" Invitations sent to: {invited}."
        if link:
            note += f"\n🔗 {link}"
        return note + _overlap_note(refusal, lang)

    if task.status == "out_of_candidates":
        proposed = task.proposed_out_of_slot
        await _record_booking(settings, task, call_sid, BookingResult.OUT_OF_SLOTS, proposed)
        if lang == "de":
            return (
                f"📲 {contact} hat eine Zeit außerhalb der freien Slots vorgeschlagen ({proposed}). "
                "Ich habe nicht zugesagt — bitte prüfen und Bescheid geben, dann melde ich mich dort zurück."
            )
        return (
            f"📲 {contact} proposed a time outside the free slots ({proposed}). "
            "I did not commit — please check and let me know, and I'll confirm back with them."
        )

    # pending / no agreement: the outcome-extraction report covers the
    # conversation; add the offered slots for transparency.
    await _record_booking(settings, task, call_sid, BookingResult.DECLINED, task.status)
    slots = "; ".join(describe_slot(datetime.fromisoformat(c), lang) for c in task.candidates)
    if lang == "de":
        return f"ℹ️ Kein Termin vereinbart. Angebotene Slots: {slots}."
    return f"ℹ️ No appointment was agreed. Offered slots: {slots}."


async def _write_calendar_event(
    tools: ToolRegistry, settings: Any, task: AppointmentTask, call_sid: str
) -> tuple[str, str]:
    """Idempotent, retried calendar write. The idempotency key is the task id
    (stable across dial attempts), stored in the event's extended properties —
    a retry after a timeout that actually wrote never duplicates. The event
    description carries the call SID so the event links back to the call
    (/transcript <sid>).

    The slot was free when it was offered, but the calendar may have changed since
    (redials can take hours). The write first runs the tool's overlap check; if that
    refuses, the slot is booked anyway. This is the one place ``allow_overlap`` is set
    without asking the owner: the other party has already been told the appointment
    stands, so leaving it out of the calendar would turn a visible double-booking into
    a missed appointment. The owner's report says what it overlaps.

    Returns:
        The tool's result, and the overlap check's refusal ("" when the slot was free).
    """
    start = datetime.fromisoformat(task.agreed_start)
    end = start + timedelta(minutes=task.duration_minutes)
    tz = get_voice_timezone(settings)
    location = task.location_or_meet.strip()
    add_meet = location.lower() in _MEET_KEYWORDS

    args: dict[str, Any] = {
        "summary": task.topic if not task.contact_name else f"{task.topic} — {task.contact_name}",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "calendar_id": str(getattr(settings, "scheduling_calendar_id", "") or "primary"),
        "description": f"Scheduled by Pincer voice call {call_sid} (task {task.task_id}).",
        "timezone": str(tz),
        "attendees": task.attendees,
        "send_updates": "all",
        "idempotency_key": f"pincer-appointment-{task.task_id}",
    }
    if add_meet:
        args["add_meet_link"] = True
    elif location:
        args["location"] = location

    result = await _create_with_retry(tools, args, task)
    if not result.startswith(CONFLICT_MARKER):
        return result, ""
    logger.warning("Overlap check refused the agreed slot; booking as agreed [task=%s]", task.task_id)
    return await _create_with_retry(tools, {**args, "allow_overlap": True}, task), result


def _overlap_note(refusal: str, lang: str) -> str:
    """The owner's report on an agreed slot the overlap check refused: "Title (slot), ..." ("" if it was free)."""
    if not refusal:
        return ""
    if refusal.startswith(UNCHECKED_MARKER):
        if lang == "de":
            return (
                "\n⚠️ Der Kalender konnte nicht vollständig auf Überschneidungen geprüft werden. "
                "Wie am Telefon vereinbart eingetragen — bitte kurz prüfen."
            )
        return (
            "\n⚠️ The calendar could not be fully checked for overlaps. Booked as agreed on the call — please check it."
        )
    parts = []
    for conflict in listed_conflicts(refusal):
        try:
            start = datetime.fromisoformat(conflict.start)
        except ValueError:
            when = conflict.start
        else:
            all_day = "ganztägig" if lang == "de" else "all day"
            when = f"{describe_day(start, lang)}, {all_day}" if conflict.all_day else describe_slot(start, lang)
        parts.append(f"{conflict.title} ({when})")
    listed = ", ".join(parts)
    if lang == "de":
        return (
            f"\n⚠️ Überschneidet sich mit: {listed}. Wie am Telefon vereinbart "
            "eingetragen — bitte einen der Termine verschieben, falls nötig."
        )
    return f"\n⚠️ It overlaps: {listed}. Booked as agreed on the call — move one of them if needed."


async def _create_with_retry(tools: ToolRegistry, args: dict[str, Any], task: AppointmentTask) -> str:
    last_error: Exception | None = None
    for attempt, delay in enumerate((0.0, *CALENDAR_RETRY_DELAYS_S)):
        if delay:
            await asyncio.sleep(delay)
        try:
            result = str(await tools.execute("google__create_event", dict(args)))
            if attempt:
                logger.info("Calendar write succeeded on retry %d [task=%s]", attempt, task.task_id)
            return result
        except Exception as e:
            last_error = e
            logger.warning("Calendar write attempt %d failed [task=%s]: %s", attempt + 1, task.task_id, e)
    raise last_error if last_error else RuntimeError("calendar write failed")
