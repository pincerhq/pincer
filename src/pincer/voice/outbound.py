"""
Outbound call initiator — agent tool to place phone calls on behalf of users.

Validates numbers, checks approval, calls Twilio REST API, and connects
the call to the voice gateway.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pincer.core.phone import normalize_e164
from pincer.utils.shield import shielded
from pincer.voice.briefing import BriefingError, CallBriefing, log_briefing_bound
from pincer.voice.engine import CLAIMED_SID_KEY
from pincer.voice.threads import KIND_FOLLOWUP, KIND_ORIGIN, ThreadError, truncate
from pincer.voice.twilio_rest import DialOutcomeUnknown

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

TOOL_NAME = "make_phone_call"
# Dials through make_phone_call too, and its result names the call the same way.
APPOINTMENT_TOOL_NAME = "schedule_appointment_call"
# make_phone_call `context`: what the call is for (a tool_policy.CALL_KIND_*), set by trusted code only.
CTX_CALL_KIND = "call_kind"
# What every surface gets back when the daily budget is reached (Q12). The
# dashboard maps it to 402 (api/voice._ERROR_STATUS).
BUDGET_REFUSAL = "Error: daily budget reached, call not placed."
# When the budget cannot be read (cost DB down or locked): the dial fails closed.
BUDGET_CHECK_FAILED = "Error: could not check the daily budget, call not placed."
# The line a placed call's result names it on. Only a placed call's result has
# it; an "Error..." result may name a SID in passing, but no report follows it.
_CALL_SID_LINE = "Call SID: {}"
_CALL_SID_LINE_RE = re.compile(r"^Call SID: (\S+)$", re.MULTILINE)


# The results of a dial that was never bound: over before Twilio confirmed it,
# or never confirmed. They speak to the agent; a notice to the user tells them
# apart with the two functions below and words them itself.
_ENDED_DIAL = "Error: the call to {number} was placed ({call_sid}) but already ended: {status}."
_ENDED_DIAL_RE = re.compile(r"^Error: the call to \S+ was placed \(\S+\) but already ended: (\S+)\.$")
_UNCONFIRMED_DIAL_START = "Error: Twilio did not confirm the call to "
_UNCONFIRMED_DIAL = (
    _UNCONFIRMED_DIAL_START + "{number}, and it may still be ringing. "
    "Do not call again right away; check the call log first."
)


def ended_dial_status(result: str) -> str:
    """Twilio's status of a call that was over before its dial was confirmed, or "" for any other result."""
    match = _ENDED_DIAL_RE.match(result)
    return match.group(1) if match else ""


def is_unconfirmed_dial(result: str) -> bool:
    """Whether a make_phone_call result says Twilio never confirmed the call: it may have rung."""
    return result.startswith(_UNCONFIRMED_DIAL_START)


@dataclass(frozen=True)
class CallRouting:
    """Who a call reports to, and which booking it belongs to.

    The field names are the keys of make_phone_call's `context` and the keyword
    arguments of `status_notify.register_outbound_call`.
    """

    #: The Pincer identity that asked for the call ("" for the dashboard).
    pincer_user_id: str = ""
    #: The chat session it was asked for in ("" for calls with no chat).
    session_key: str = ""
    #: On an appointment redial, the SID of the first dial ("" otherwise).
    first_call_sid: str = ""

    @classmethod
    def from_context(cls, context: dict[str, Any]) -> CallRouting:
        return cls(**{f.name: str(context.get(f.name) or "") for f in fields(cls)})

    def as_fields(self) -> dict[str, str]:
        return {f.name: getattr(self, f.name) for f in fields(self)}


def placed_call_sid(result: str) -> str:
    """The SID of the call a make_phone_call result placed, or "" when none was."""
    if result.startswith("Error"):
        return ""
    match = _CALL_SID_LINE_RE.search(result)
    return match.group(1) if match else ""


logger = logging.getLogger(__name__)

#: SGR/CSI sequences. `TwilioRestException.__str__` colours its output whenever
#: stderr is a tty, and its own source notes the hazard: "someone might catch
#: this error and try to display the message from it to an end user". We do
#: exactly that — the dashboard shows `detail` verbatim — so the codes are
#: stripped here rather than left to paint `[31m[49m` across the caller's UI.
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


#: Twilio codes that all mean "the number you dialled *from* is not usable on
#: this account". Twilio names the number but not the knob that sets it, and the
#: owner reading the dashboard has no way to know it is an env var — so we say.
_FROM_NUMBER_CODES = frozenset({21210, 21212, 21606, 21659})

#: The rejecting account is in the request URI Twilio echoes back
#: (`/Accounts/AC…/Calls.json`). Naming it turns the most common cause of this
#: failure — credentials pointing at a different Twilio project than the one
#: that owns the number — from a guess into something you can read off.
_ACCOUNT_SID_RE = re.compile(r"/Accounts/(AC[0-9a-fA-F]{32})/")


def _from_number_hint(exc: Exception) -> str:
    match = _ACCOUNT_SID_RE.search(str(getattr(exc, "uri", "") or ""))
    account = f" account {match.group(1)}" if match else " the account in PINCER_TWILIO_ACCOUNT_SID"
    return (
        f"Set PINCER_TWILIO_PHONE_NUMBER to a number{account} has purchased or "
        "verified, or point PINCER_TWILIO_ACCOUNT_SID/AUTH_TOKEN at the project "
        "that owns the number you want to call from."
    )


def twilio_error_text(exc: Exception) -> str:
    """A one-line, human-readable rendering of a failed Twilio request.

    `str(TwilioRestException)` is a multi-line, ANSI-coloured block built for a
    terminal. Every field it prints is available as an attribute, so we format
    the useful ones ourselves and get a message that is safe to log, to return
    over HTTP and to show to an owner.
    """
    msg = getattr(exc, "msg", None)
    code = getattr(exc, "code", None)
    status = getattr(exc, "status", None)
    if msg:
        parts = [str(msg).strip()]
        if code in _FROM_NUMBER_CODES:
            parts.append(_from_number_hint(exc))
        if code:
            parts.append(f"(Twilio error {code}: https://www.twilio.com/docs/errors/{code})")
        elif status:
            parts.append(f"(HTTP {status})")
        return " ".join(parts)
    return _ANSI_RE.sub("", str(exc)).strip()


_daily_outbound_counts: dict[str, dict[str, int]] = {}


def _today_str() -> str:
    """Daily-limit day boundary in the configured voice timezone (not UTC)."""
    try:
        from pincer.config import get_settings
        from pincer.voice.localtime import voice_today_str

        return voice_today_str(get_settings())
    except Exception:
        return datetime.now(UTC).strftime("%Y-%m-%d")


def _check_daily_limit(user_id: str, max_daily: int) -> bool:
    """Check if user has exceeded daily outbound call limit."""
    today = _today_str()
    user_counts = _daily_outbound_counts.setdefault(user_id, {})
    count = user_counts.get(today, 0)
    return count < max_daily


def _increment_daily_count(user_id: str) -> None:
    today = _today_str()
    user_counts = _daily_outbound_counts.setdefault(user_id, {})
    user_counts[today] = user_counts.get(today, 0) + 1


def validate_e164(number: str) -> str | None:
    """Validate and normalize a phone number to E.164 format."""
    return normalize_e164(number)


async def _audit_block(decision: Any, number: str, user_id: str, channel: str) -> None:
    """Record a gate-blocked dial attempt (best effort — never breaks the tool)."""
    try:
        from pincer.security.audit import AuditAction, AuditEntry, get_audit_logger
        from pincer.voice.pii_guard import mask_phone_number

        audit = await get_audit_logger()
        await audit.log(
            AuditEntry(
                user_id=user_id or "unknown",
                action=AuditAction.VOICE_CALL_BLOCKED,
                tool=TOOL_NAME,
                input_summary=f"blocked: {decision.reason}",
                output_summary=mask_phone_number(number),
                approved=False,
                channel=channel or "voice",
                metadata={"reason": str(decision.reason), "retry_after_min": decision.retry_after_min},
            )
        )
    except Exception:  # pragma: no cover — auditing must not break the gate
        logger.debug("Audit logging of blocked call failed", exc_info=True)


async def _refuse_over_budget(settings: Any, number: str, user_id: str, language: str) -> str:
    """No dial: log it, and close a call record with reason `budget` (no CallSid, so a pending key)."""
    from pincer.observability.failure_codes import FailureCode
    from pincer.voice.language import resolve_call_language
    from pincer.voice.telemetry import hooks as telemetry

    logger.warning("make_phone_call refused for user %s: daily budget reached", user_id)
    trace_key = f"pending-{uuid4().hex}"
    telemetry.dial_requested(
        trace_key,
        to_number=number,
        engine=str(getattr(settings, "voice_engine", "") or ""),
        language=resolve_call_language(settings, language),
    )
    await telemetry.dial_refused(trace_key, failure_code=FailureCode.BUDGET.value, reason="budget")
    return BUDGET_REFUSAL


def _voice_engine() -> Any:
    """The live engine, or None when voice is not running in this process
    (API-only deployments, tests). Pre-registration is best effort: without an
    engine there is no relay socket to race with."""
    try:
        from pincer.voice.twiml_server import get_engine

        return get_engine()
    except Exception:  # pragma: no cover — voice extra not installed
        return None


async def _validate_thread(settings: Any, thread_id: str) -> None:
    """Sprint 13 §4.2: a supplied thread must exist and must not be closed —
    checked BEFORE dialling, so a rejected follow-up never costs a phone call."""
    from pincer.voice.threads import get_thread_manager

    thread = await get_thread_manager(settings).get(thread_id)
    if thread is None:
        raise ThreadError(f"Thread {thread_id} does not exist.")
    if thread.status == "closed":
        raise ThreadError(
            f"Thread {thread_id} is closed and cannot take further calls. "
            "Start a new thread and reference this one in its subject."
        )


async def _attach_thread(
    settings: Any,
    call_sid: str,
    *,
    thread_id: str,
    kind: str,
    subject: str,
    number: str,
    contact_name: str,
    language: str,
    owner_user_id: str,
) -> None:
    """Sprint 13 §2/§4: put the new call in its thread, creating the thread for
    a fresh task call. Best effort — thread bookkeeping must never turn a
    placed call into a reported failure.

    ``owner_user_id`` is the Pincer identity that placed the call: it owns a
    new thread, and claims an existing one that has no owner yet (#253)."""
    from pincer.voice.threads import KIND_ORIGIN, ORIGIN_USER_TASK, get_thread_manager

    manager = get_thread_manager(settings)
    try:
        if not thread_id:
            thread = await manager.create(
                subject=subject,
                origin=ORIGIN_USER_TASK,
                primary_number=number,
                contact_name=contact_name,
                language=language,
                owner_user_id=owner_user_id,
            )
            thread_id, kind = thread.thread_id, KIND_ORIGIN
        else:
            await manager.claim_owner(thread_id, owner_user_id)
        await manager.attach(call_sid, thread_id, kind or KIND_ORIGIN)
    except Exception:
        logger.exception("Thread attach failed for call %s — the call itself is unaffected", call_sid)


# Twilio call statuses under which a dial is still a live call worth briefing.
# Anything else found by the post-timeout lookup is over (completed, busy,
# no-answer, failed, canceled) and must not be promoted: the status callback
# that would have cleaned it up has already come and gone.
LIVE_CALL_STATUSES = frozenset({"queued", "initiated", "ringing", "in-progress"})


def _shielded[T](coro: Awaitable[T]) -> asyncio.Future[T]:
    """`shielded` for outbound bookkeeping: a half-written cooldown or binding is still finished, and its
    failure logged, once the awaiting turn is cancelled."""
    return shielded(coro, logger=logger, failure="Shielded outbound bookkeeping failed")


async def _find_unconfirmed_dial(dialer: Any, settings: Any, to_number: str, dialed_at: datetime) -> Any | None:
    """The call Twilio placed for an unconfirmed dial, or None when none is found.

    Only the lookup: what the result means (live, ended, unknown) and what
    gets recorded for it is decided by the caller, after it has read the
    relay claim again. A lookup that fails is the same as finding nothing.
    """
    try:
        return await dialer.find_call(to=to_number, from_=settings.twilio_phone_number, since=dialed_at)
    except Exception:
        logger.exception("Lookup of an unconfirmed dial to %s failed", to_number)
        return None


async def _record_ended_unconfirmed(trace_key: str, call_sid: str, status: str) -> None:
    """Telemetry for a timed-out dial Twilio placed but which is already over."""
    from pincer.observability.failure_codes import NOT_CONNECTED_STATUS, FailureCode
    from pincer.voice.telemetry import hooks as telemetry
    from pincer.voice.telemetry.outcomes import STATUS_FAILED

    telemetry.dial_accepted(trace_key, call_sid)
    # Twilio's status is not ours: `completed` here means a call nobody was
    # briefed for, never a success. busy / no-answer / failed / canceled have
    # their codes; anything else is unknown.
    await telemetry.call_ended(
        call_sid,
        status=STATUS_FAILED,
        failure_code=str(NOT_CONNECTED_STATUS.get(status, FailureCode.UNKNOWN)),
        termination_reason="ended_before_confirmed",
    )


@dataclass
class _OutboundDial:
    """One attempt of make_phone_call, from the pre-registration on: what the
    bookkeeping after the dial needs, whichever way the dial ends."""

    settings: Any
    number: str
    briefing: CallBriefing
    language: str
    trace_key: str
    engine: Any
    pre_state: Any
    #: The channel's own id: the per-user daily limit counts it.
    user_id: str
    #: The Pincer identity the call log names.
    logged_user: str
    channel: str
    routing: CallRouting
    tool_grants: list[str]
    purpose: str
    instructions: str
    target_name: str
    thread_id: str
    thread_kind: str
    thread_subject: str

    def claimed(self) -> str:
        """The SID engine.claim_pending_outbound bound this dial to, or "".

        Set when the relay setup beat the REST response: the call is live and
        briefed under that SID."""
        return str(self.pre_state.metadata.get(CLAIMED_SID_KEY) or "") if self.pre_state is not None else ""

    def drop_pending(self) -> None:
        """Nothing can bind to the temporary key any more, and a later setup
        to this number must not claim its stale briefing."""
        if self.engine is not None and self.pre_state is not None:
            self.engine.discard_pending(self.pre_state)

    async def record(self, call_sid: str = "") -> None:
        """The daily-cap and target-cooldown entry for this attempt."""
        from pincer.voice.safety_gates import record_outbound_call

        await record_outbound_call(
            self.settings, self.number, user_id=self.logged_user, channel=self.channel, call_sid=call_sid
        )

    async def settle_unbound(self, *, unknown_error: str = "", ended_sid: str = "", ended_status: str = "") -> None:
        """Close a dial that will never be bound: its outcome is unknown, or
        Twilio placed it but it was over before it was confirmed. It still
        counts toward the daily limit and the target cooldown, so a retry
        cannot ring the same person twice or slip past the cap.

        Every write runs in one shielded task, cooldown first: two shields in
        a row let a second cancel skip the second write. The telemetry runs
        even when the cooldown write fails, or the pre-dial trace stays open."""
        from pincer.voice.telemetry import hooks as telemetry

        self.drop_pending()
        _increment_daily_count(self.user_id)

        async def _write() -> None:
            try:
                await self.record(ended_sid)
            finally:
                if ended_sid:
                    await _record_ended_unconfirmed(self.trace_key, ended_sid, ended_status)
                else:
                    await telemetry.dial_unknown(self.trace_key, error=unknown_error)

        await _shielded(_write())

    async def bind_placed_call(self, call_sid: str) -> bool:
        """The bookkeeping every placed call gets: binding, limit and
        cooldown, thread, report routing. Shielded by its callers: it also
        runs when the turn that dialed is being cancelled, and a call left
        half-bound has no report and no thread. True when the call is already
        over (the relay claimed it and it ended in the request window)."""
        from pincer.voice.status_notify import track_outbound_call
        from pincer.voice.telemetry import hooks as telemetry

        telemetry.dial_accepted(self.trace_key, call_sid)
        if self.engine is not None and self.pre_state is not None:
            await self.engine.promote_pending(self.pre_state, call_sid)
        # A dial the relay claimed can be over before the REST call returns:
        # answered, talked and hung up inside the request window. It happened,
        # so it is recorded and threaded, but nobody is told it is ringing.
        finished = self.engine is not None and self.engine.get_call_state(call_sid) is None
        log_briefing_bound(call_sid, self.briefing)

        _increment_daily_count(self.user_id)
        try:
            await self.record(call_sid)
        except Exception:
            # The phone is ringing: an error here would report the call as not
            # placed and leave it without a thread or a report.
            logger.exception("Placed call %s not recorded: the daily cap and the cooldown miss it", call_sid)

        # Sprint 13: the call joins (or starts) the thread for this matter
        # before any status update, so the thread id is already on the call row
        # when the engine builds the first turn's THREAD CONTEXT block.
        await _attach_thread(
            self.settings,
            call_sid,
            thread_id=self.thread_id,
            kind=self.thread_kind,
            subject=str(self.thread_subject or "").strip() or truncate(self.purpose, 120),
            number=self.number,
            contact_name=self.target_name,
            language=self.language,
            owner_user_id=self.routing.pincer_user_id,
        )

        # T1.5: live status updates back to the initiating user (max 3/call)
        # Issue #303: the chat session it was asked in gets the final report,
        # and the origin row keeps that routing across a restart.
        await track_outbound_call(
            call_sid,
            user_id=self.user_id,
            channel=self.channel,
            purpose=self.purpose,
            target_number=self.number,
            language=self.language,
            target_name=self.target_name,
            instructions=self.instructions,
            tool_grants=self.tool_grants,
            **self.routing.as_fields(),
        )
        return finished


async def make_phone_call(
    target_number: str,
    purpose: str,
    instructions: str = "",
    max_duration: int = 300,
    language: str = "",
    context: dict | None = None,
    target_name: str = "",
    thread_id: str = "",
    thread_kind: str = "",
    thread_subject: str = "",
    source: str = "",
    allow_tools: list[str] | None = None,
    registered_tools: Callable[[], Iterable[str]] | None = None,
) -> str:
    """Place a phone call to a number on behalf of the user.

    target_number: Phone number in E.164 format (e.g. +14155551234)
    purpose: What the call is about (e.g. 'Reschedule dentist appointment')
    instructions: Specific instructions for the agent during the call
    max_duration: Maximum call duration in seconds (default 300)
    language: Call language ('en', 'de', or 'uk'); empty = default language setting
    target_name: Who is being called (optional)
    thread_id: Continue an existing call thread (Sprint 13 §4.2); empty starts a new one
    thread_kind: Internal — how the call attaches (origin | retry | followup); callers
        that pass a thread_id but no kind get `followup`
    thread_subject: Internal — title for the thread created when thread_id is empty
    source: Internal — which surface asked for the call (dashboard | chat | api | scheduler)
    allow_tools: Extra in-call tools you grant for THIS call (e.g. ["google__create_event",
        "google__update_event"] to book or move an event in the user's calendar, or
        ["websearch__search"]). The call always has calendar reads, contact lookup, the user's memory,
        and messages/notes to the user; grant writes only when the task needs them. Each write still
        waits for the user's approval unless their approval policy allows it. Only call-safe tools
        can be granted: anything else is rejected and the call is not placed.
    registered_tools: Internal — the registry's tool names (the chat tool wires
        it); `allow_tools` must name tools this setup has. None checks by tier only.

    purpose and instructions are the agent's briefing for the call: purpose is
    the reason and goal the agent opens the call with, and it is REQUIRED.
    """
    from pincer.config import get_settings

    settings = get_settings()

    if not settings.voice_enabled:
        logger.info("make_phone_call aborted: voice_enabled=false")
        return "Error: Voice calling is not enabled. Set PINCER_VOICE_ENABLED=true."

    if not settings.voice_outbound_enabled:
        logger.info("make_phone_call aborted: voice_outbound_enabled=false")
        return "Error: Outbound calling is disabled. Set PINCER_VOICE_OUTBOUND_ENABLED=true."

    if not settings.voice_webhook_base_url or not settings.voice_webhook_base_url.strip().startswith("http"):
        logger.info("make_phone_call aborted: webhook URL missing or invalid")
        return (
            "Error: PINCER_VOICE_WEBHOOK_BASE_URL must be set to a public HTTPS URL for outbound calls. "
            "Use ngrok or a deployed URL."
        )

    validated = validate_e164(target_number)
    if not validated:
        logger.info("make_phone_call aborted: invalid E.164 format for %s", target_number)
        return f"Error: Invalid phone number format: {target_number}. Use E.164 format (e.g. +14155551234)."

    # The briefing is validated BEFORE the gate, the thread and the dial: a
    # call the agent cannot open with a task is not worth placing, and an
    # empty-purpose call has never been anything but a generic monologue.
    try:
        briefing = CallBriefing.create(
            purpose,
            target_name=target_name,
            language=language,
            source=source,
            instructions=instructions,
        )
    except BriefingError as e:
        logger.info("make_phone_call aborted: %s", e)
        return f"Error: {e}"

    # Issue #252: the owner's per-call grants, validated against the in-call
    # tier table before anything is dialled. A rejected name is an error the
    # agent sees, never silently dropped (it would believe the call can do it).
    from pincer.voice.tool_policy import is_owner_identity, validate_tool_grants

    try:
        tool_grants, rejected_tools = validate_tool_grants(allow_tools)
    except TypeError:
        logger.info("make_phone_call aborted: allow_tools is a %s", type(allow_tools).__name__)
        return 'Error: allow_tools must be a list of tool names, e.g. ["google__create_event"].'
    if rejected_tools:
        logger.info("make_phone_call aborted: tools not grantable on a call: %s", rejected_tools)
        return (
            f"Error: these tools cannot be used on a phone call: {', '.join(rejected_tools)}. "
            "Grant only call-safe tools (calendar, web search), or leave allow_tools empty."
        )
    if tool_grants and registered_tools is not None:
        try:
            registered = frozenset(registered_tools())
        except Exception:
            logger.warning("Registered tools unavailable — checking allow_tools by tier only", exc_info=True)
            registered = None
        if registered is not None:
            tool_grants, missing_tools = validate_tool_grants(allow_tools, available=registered)
            if missing_tools:
                logger.info("make_phone_call aborted: granted tools not available here: %s", missing_tools)
                return (
                    f"Error: these tools are not available in this setup: {', '.join(missing_tools)} "
                    "(the integration is not connected). Place the call without them, or tell the user."
                )

    thread_id = str(thread_id or "").strip()
    attach_kind = str(thread_kind or "").strip() or (KIND_FOLLOWUP if thread_id else KIND_ORIGIN)
    if thread_id:
        try:
            await _validate_thread(settings, thread_id)
        except ThreadError as e:
            logger.info("make_phone_call aborted: %s", e)
            return f"Error: {e}"

    ctx = context or {}
    user_id = ctx.get("user_id", "unknown")
    # Issue #252: grants are owner authority, and only a real Pincer identity
    # holds it (demo, dashboard, canary and context-less calls stay `remote`,
    # where a grant would be silently ignored) — so refuse instead of dropping.
    routing = CallRouting.from_context(ctx)
    owner_identity = routing.pincer_user_id
    # The call log and the audit trail name the Pincer identity when there is
    # one, so `profile_id` resolves and the rows follow a rename; `user_id` is
    # the channel's own id (Telegram `12345`), which names no profile.
    logged_user = owner_identity or user_id
    if tool_grants and not is_owner_identity(owner_identity):
        logger.info("make_phone_call aborted: allow_tools without an owner identity (user %s)", user_id)
        return "Error: allow_tools needs a signed-in Pincer user. Place the call without it."

    # Q12: over the daily budget a new call may not start. Checked before the
    # daily limit and the outbound gate, so a refusal uses neither.
    from pincer.services.costs import daily_budget_reached

    try:
        over_budget = await daily_budget_reached(settings)
    except Exception:
        # Fails closed: nobody is on the line yet, every surface can retry, and
        # the outbound gate right after reads the same database anyway.
        logger.warning("make_phone_call refused for user %s: daily budget check failed", user_id, exc_info=True)
        return BUDGET_CHECK_FAILED
    if over_budget:
        return await _refuse_over_budget(settings, validated, user_id, language)

    if not _check_daily_limit(user_id, settings.voice_outbound_max_daily):
        logger.info("make_phone_call aborted: per-user daily limit reached for user %s", user_id)
        return f"Error: Daily outbound call limit reached ({settings.voice_outbound_max_daily}). Try again tomorrow."

    # T8.3: the single server-side abuse gate — do-not-call list, quiet hours,
    # global daily cap, per-target cooldown. Every channel reaches Twilio
    # through this function, so there is no path around it, and automatic
    # retries consume the same budget (no retry storms).
    from pincer.voice.language import resolve_call_language
    from pincer.voice.safety_gates import check_outbound_allowed

    gate_language = resolve_call_language(settings, language)
    decision = await check_outbound_allowed(settings, validated, user_id=user_id, language=gate_language)
    if not decision.allowed:
        logger.warning(
            "make_phone_call blocked by outbound gate [%s] for user %s",
            decision.reason,
            user_id,
        )
        await _audit_block(decision, validated, logged_user, ctx.get("channel", ""))
        return f"Error: {decision.message}"

    try:
        base_url = settings.voice_webhook_base_url.strip().rstrip("/")
        status_url = f"{base_url}/api/apps/twilio/status"

        from pincer.voice.twiml_builder import build_connect_twiml

        # Sprint 2: language is a parameter of the call
        call_language = gate_language

        # Consent announcement plays as soon as the callee answers; the shared
        # builder (T4.1) picks engine, TTS provider, and voice from settings.
        twiml_str = build_connect_twiml(
            settings,
            direction="outbound",
            language=call_language,
            counterparty=validated,
        )

        call_kwargs: dict = {
            "to": validated,
            "from_": settings.twilio_phone_number,
            "twiml": twiml_str,
            "status_callback": status_url,
            "status_callback_event": ["ringing", "answered", "completed"],
            # TwiML execution errors play Pincer's own localized apology (and
            # land in our logs with ErrorCode) instead of Twilio's canned
            # "an application error has occurred".
            "fallback_url": f"{base_url}/api/apps/twilio/fallback",
            "fallback_method": "POST",
            "timeout": 30,
            "time_limit": min(max_duration, settings.voice_max_call_duration),
        }
        # T1.3: Answering Machine Detection — voicemail is detected and
        # reported to the user, never conversed with (see twiml_server /amd).
        #
        # AsyncAmd is required, not a tuning knob. Twilio's default is
        # synchronous AMD, which *blocks the call* until detection finishes:
        # the callee picks up and hears pure silence — no welcomeGreeting, no
        # ConversationRelay — for as long as detection takes, up to
        # machine_detection_timeout (30s default). Async AMD connects the
        # callee immediately and posts the verdict to the callback below,
        # which is the only thing we ever used it for.
        if getattr(settings, "voice_machine_detection", True):
            call_kwargs["machine_detection"] = "Enable"
            call_kwargs["async_amd"] = "true"
            call_kwargs["async_amd_status_callback"] = f"{base_url}/api/apps/twilio/amd"
            call_kwargs["async_amd_status_callback_method"] = "POST"

        # §2 Fix A: the briefed state exists BEFORE the dial, so a relay
        # `setup` that beats the REST response finds a briefed call instead of
        # inventing an unbriefed inbound one.
        engine = _voice_engine()
        pre_state = None
        if engine is not None:
            from pincer.voice.tool_policy import (
                META_CALL_KIND,
                META_OWNER_CHANNEL,
                META_OWNER_GRANTS,
                META_OWNER_PINCER_ID,
                META_OWNER_SESSION,
                META_OWNER_USER,
            )

            call_meta: dict[str, Any] = {}
            if user_id and user_id != "unknown" and is_owner_identity(owner_identity):
                call_meta = {
                    META_OWNER_USER: user_id,
                    META_OWNER_CHANNEL: str(ctx.get("channel", "") or ""),
                    META_OWNER_GRANTS: tool_grants,
                    META_OWNER_PINCER_ID: owner_identity,
                    META_OWNER_SESSION: routing.session_key,
                }
            if ctx.get(CTX_CALL_KIND):
                call_meta[META_CALL_KIND] = str(ctx[CTX_CALL_KIND])
            pre_state = await engine.register_pending_outbound(
                briefing, validated, language=call_language, instructions=briefing.instructions, metadata=call_meta
            )

        # Telephony telemetry starts BEFORE the dial: an outbound call that
        # Twilio rejects has no CallSid, and without a pre-dial trace it would
        # be invisible in the dashboard exactly when someone asks why the call
        # never happened. The temporary key is re-bound to the real SID below.
        from pincer.voice.telemetry import hooks as telemetry

        # Unique per ATTEMPT, not per destination. Keyed on the number, two
        # calls to the same callee collided: the second `start_call` found the
        # first's still-live pending entry and returned its tracer, so the
        # second call's pre-dial events landed on the first call's row and its
        # own `dial_accepted` re-key then found nothing to re-key.
        trace_key = pre_state.call_sid if pre_state is not None else f"pending-{uuid4().hex}"
        telemetry.dial_requested(
            trace_key,
            to_number=validated,
            engine=str(getattr(settings, "voice_engine", "") or ""),
            language=call_language,
        )

        # The engine and TwilioRest share create_call / find_call.
        dialer: Any
        if engine is not None:
            dialer = engine
        else:
            # No voice engine in this process (API-only deployment): a
            # one-off session, closed here so it never outlives its loop.
            from pincer.voice.twilio_rest import TwilioRest

            dialer = TwilioRest(settings)
        dialed_at = datetime.now(UTC)

        from pincer.voice.status_notify import notify_dialing

        dial = _OutboundDial(
            settings=settings,
            number=validated,
            briefing=briefing,
            language=call_language,
            trace_key=trace_key,
            engine=engine,
            pre_state=pre_state,
            user_id=user_id,
            logged_user=logged_user,
            channel=ctx.get("channel", ""),
            routing=routing,
            tool_grants=tool_grants,
            purpose=purpose,
            instructions=str(instructions or "").strip(),
            target_name=str(target_name or "").strip(),
            thread_id=thread_id,
            thread_kind=attach_kind,
            thread_subject=thread_subject,
        )

        call_sid = ""
        dial_error = ""
        found: Any = None
        try:
            try:
                call = await dialer.create_call(**call_kwargs)
                call_sid = str(call.sid)
            except DialOutcomeUnknown as unknown:
                # A timeout or a connection dropped mid-response is not a
                # rejection: Twilio may have accepted the POST and the phone
                # may already be ringing — or answered, in which case the
                # relay setup has claimed the pending state by callee number
                # (engine.claim_pending_outbound) and the SID is known here.
                # Claimed, so placed — even if the call is already over,
                # which a live lookup would mistake for "never bound".
                dial_error = str(unknown)
                call_sid = dial.claimed()
                if not call_sid:
                    found = await _find_unconfirmed_dial(dialer, settings, validated, dialed_at)
                    # The setup can claim the dial while the lookup is in
                    # flight. A claim wins over whatever the lookup saw:
                    # Twilio's call list lags, and a claimed call that has
                    # already ended still happened.
                    call_sid = dial.claimed()
                    if call_sid:
                        logger.warning(
                            "Outbound dial to %s unconfirmed (%s); the relay bound it as %s",
                            validated,
                            dial_error,
                            call_sid,
                        )
            finally:
                if engine is None:
                    await dialer.aclose()
        except asyncio.CancelledError:
            # The turn that called the tool was cancelled before the dial was
            # bound: mid-POST, or during the lookup after a timeout. Nothing
            # has been recorded for it yet. A call the relay already claimed
            # is live and briefed, so it is bound like any placed call.
            # Otherwise Twilio may still place it: an unknown outcome.
            placed = call_sid or dial.claimed()
            try:
                if placed:
                    await _shielded(dial.bind_placed_call(placed))
                else:
                    await dial.settle_unbound(unknown_error="CancelledError: dial outcome unknown")
            except Exception:
                # A failed write must not replace the cancellation: the turn
                # was cancelled and has to stop, not report "Error placing
                # call" and carry on after a barge-in.
                logger.exception("Bookkeeping for the cancelled dial to %s failed", validated)
            raise
        except Exception as e:
            await telemetry.dial_rejected(trace_key, error=f"{type(e).__name__}: {e}"[:160])
            dial.drop_pending()
            raise

        if not call_sid and found is not None:
            found_sid = str(found.sid)
            status = str(getattr(found, "status", "") or "").lower()
            if status in LIVE_CALL_STATUSES:
                logger.warning(
                    "Outbound dial to %s unconfirmed but Twilio placed it as %s (%s)", validated, found_sid, status
                )
                call_sid = found_sid
            else:
                # Placed, but over before Twilio confirmed it (busy, declined,
                # failed...): a real attempt for the limit and the cooldown,
                # but no live call to brief, notify about, or thread.
                logger.warning(
                    "Outbound dial to %s unconfirmed; placed as %s but already ended (%s)", validated, found_sid, status
                )
                await dial.settle_unbound(ended_sid=found_sid, ended_status=status)
                return _ENDED_DIAL.format(number=validated, call_sid=found_sid, status=status or "unknown")

        if not call_sid:
            logger.warning(
                "Outbound dial to %s unconfirmed (%s) with no call found; outcome unknown", validated, dial_error
            )
            # A relay setup for an unbriefed outbound call is hung up.
            await dial.settle_unbound(unknown_error=dial_error)
            return _UNCONFIRMED_DIAL.format(number=validated)

        finished = await _shielded(dial.bind_placed_call(call_sid))
        if finished:
            logger.info("Outbound call placed and already finished: %s -> %s", call_sid, validated)
            return (
                f"Call placed and already finished.\n{_CALL_SID_LINE.format(call_sid)}\n"
                f"To: {validated}\nThe call report follows."
            )
        await notify_dialing(call_sid)

        logger.info(
            "Outbound call placed: %s -> %s (purpose: %s)",
            call_sid,
            validated,
            purpose,
        )

        # Web chat gets no live "connected" push, only the final report.
        if ctx.get("channel") == "web":
            progress = "The call is now ringing. The result will appear in this chat when the call ends."
        else:
            progress = (
                "The call is now ringing. I'll update you when it connects, "
                "and the result will appear in this chat when the call ends."
            )
        return (
            f"Call initiated successfully.\n{_CALL_SID_LINE.format(call_sid)}\n"
            f"To: {validated}\nPurpose: {purpose}\n{progress}"
        )

    except ImportError:
        logger.info("make_phone_call aborted: Twilio SDK not installed")
        return "Error: Twilio SDK not installed. Install with: uv pip install 'pincer-agent[voice]'"
    except Exception as e:
        err_msg = f"Error placing call: {twilio_error_text(e)}"
        logger.warning("make_phone_call failed: %s", err_msg)
        logger.exception("Twilio exception details")
        return err_msg


def make_chat_phone_call(
    registered_tools: Callable[[], Iterable[str]],
) -> Callable[..., Awaitable[str]]:
    """The chat-tool handler for ``make_phone_call``.

    The only difference from the API path is the briefing's ``source``; both
    go through `make_phone_call`. ``context`` is a NAMED parameter on purpose:
    `ToolRegistry.execute` injects it only into handlers whose signature
    declares it, and a call placed without it has no owner (#252).
    ``registered_tools`` is always this process's registry, read at dial time
    (late MCP tools count) — the model can never supply it.
    """

    async def _make_phone_call_from_chat(context: dict | None = None, **kwargs: Any) -> str:
        from pincer.voice.briefing import SOURCE_CHAT

        kwargs.setdefault("source", SOURCE_CHAT)
        kwargs["context"] = context
        kwargs["registered_tools"] = registered_tools
        return await make_phone_call(**kwargs)

    return _make_phone_call_from_chat
