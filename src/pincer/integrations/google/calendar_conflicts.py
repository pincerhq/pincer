"""
Overlap guard for calendar writes (create, an update that changes the time, move).

Before a write, the tools look for busy events overlapping the new time — on the
target calendar and on the user's other calendars they can write to. If any
blocks the time, nothing is written: the model is told which events collide and
must ask the user whether to keep both, pick another time, or move the existing
event. It may repeat the call with ``allow_overlap=true`` only after the user
accepts the overlap (the approval policy then asks the user once more, and a
headless run may not set it at all — see ``tools.approval.CONSENT_FLAGS``).

A recurring series being moved is checked occurrence by occurrence (the next
``MAX_SERIES_INSTANCES`` within ``SERIES_HORIZON``).

The check fails closed: when a calendar could not be read completely (an error, more
events than ``MAX_LIST_PAGES`` hold, or ``CHECK_TIMEOUT_S`` passed), the write is
refused too (``UNCHECKED_MARKER``), and the user is asked whether to book without it.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple

from pincer.core.clock import load_zone
from pincer.integrations.google.calendar_render import CALENDAR_ZONE_LABEL, EVENT_LINE_RE, render_events
from pincer.integrations.google.calendar_tz import is_date_only, parse_iso
from pincer.integrations.google.quota import with_backoff

if TYPE_CHECKING:
    from collections.abc import Iterable
    from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

#: First words of a refused write (voice speech and the in-call gate key on it).
CONFLICT_MARKER = "NOT SAVED"
#: How a refusal starts when no overlap was found but the check was incomplete.
UNCHECKED_MARKER = f"{CONFLICT_MARKER} — the calendars could not be fully checked"
#: The tools with the guard, i.e. those taking ``allow_overlap``.
OVERLAP_GUARDED_TOOLS = frozenset({"google__create_event", "google__update_event", "google__move_event"})
#: Time for reading all calendars; with the write after it, under the voice tool timeout (10 s).
CHECK_TIMEOUT_S = 6.0
#: The most overlapping events listed in one refusal.
MAX_CONFLICTS = 10
#: The most calendars checked besides the target (the user's writable, visible ones).
MAX_OTHER_CALENDARS = 10
#: Pages of ``events.list`` read per calendar (250 events each); more makes the check incomplete.
MAX_LIST_PAGES = 4
_PAGE_SIZE = 250
#: How far ahead, and how many, occurrences of a moved recurring series are checked.
SERIES_HORIZON = timedelta(days=90)
MAX_SERIES_INSTANCES = 25
_WRITABLE_ROLES = frozenset({"owner", "writer"})
#: Google event types that mark a day without taking its time ("Working from home", birthdays).
_NOT_BUSY_TYPES = frozenset({"workingLocation", "birthday"})

ALLOW_OVERLAP_DESCRIPTION = (
    "Write even though the new time overlaps existing events. Leave false: the tool then refuses an "
    "overlapping time and lists the collisions. Set true ONLY after the user, told about the overlap, "
    "explicitly chose to keep both events."
)
ASK_FOR_TIME_RULE = (
    " If the user asks to move or reschedule an event without saying the new time or day, ask for it "
    "and change nothing: never pick a time yourself, unless they leave the choice to you (e.g. any free slot). "
    'Ask too when a day is named but may be the day the event is on now ("move my appointment tomorrow"). '
    'A clear new day alone ("move it to Friday") keeps the time of day.'
)
OVERLAP_RULE = (
    " If the new time overlaps an existing busy event (on any of the user's calendars), nothing is written "
    "and the collisions are returned: tell the user which events collide and ask how to proceed before "
    "calling again."
)
OVERLAP_INSTRUCTION = (
    "Tell the user about the overlap and ask whether to keep both, choose another time, or move the "
    "existing event. Only call again with allow_overlap=true after the user explicitly accepts the overlap."
)
UNCHECKED_INSTRUCTION = (
    "Nothing was saved, and there may be overlaps that were not seen. Tell the user, and ask whether to try "
    "again or save it without a complete check. Only call again with allow_overlap=true after the user "
    "explicitly agrees to that."
)
INCOMPLETE_NOTE = "Not every calendar could be fully checked: there may be more overlaps than these."


class ListedConflict(NamedTuple):
    """A colliding event as a refusal names it."""

    start: str
    title: str

    @property
    def all_day(self) -> bool:
        return is_date_only(self.start)


def listed_conflicts(refusal: str) -> list[ListedConflict]:
    """The colliding events a refusal names, for callers that only have its text (voice).

    Args:
        refusal: A tool result starting with ``CONFLICT_MARKER``.

    Returns:
        Start as shown (a bare date for an all-day event) and title, per listed event.
    """
    lines = map(EVENT_LINE_RE.match, refusal.splitlines())
    return [ListedConflict(m.group(1), m.group(3).strip()) for m in lines if m]


@dataclass(frozen=True)
class Span:
    """A half-open time range [start, end) of aware instants."""

    start: datetime
    end: datetime

    def overlaps(self, other: Span) -> bool:
        return self.start < other.end and other.start < self.end

    def within(self, other: Span) -> bool:
        return other.start <= self.start and self.end <= other.end


@dataclass(frozen=True)
class OwnEvent:
    """What identifies the event being written, so it never collides with itself.

    ``ids`` are its event IDs (for a create, every client ID it may land under);
    ``ical_uids`` match its copies on other calendars and a series' occurrences.
    """

    ids: frozenset[str] = frozenset()
    ical_uids: frozenset[str] = frozenset()

    def matches(self, event: dict[str, Any]) -> bool:
        event_id = str(event.get("id") or "")
        series = str(event.get("recurringEventId") or "")
        if str(event.get("iCalUID") or "") in self.ical_uids:
            return True
        return any(event_id == own or series == own or event_id.startswith(f"{own}_") for own in self.ids)


@dataclass(frozen=True)
class Conflict:
    """A busy event overlapping the new time, and the calendar it is on ("" = the target)."""

    event: dict[str, Any]
    calendar: str = ""


@dataclass(frozen=True)
class CheckResult:
    """What the check found, and whether it read every calendar completely."""

    conflicts: list[Conflict]
    complete: bool = True


def field_instant(field: dict[str, Any], zone: ZoneInfo) -> datetime | None:
    """A stored or requested start/end as an aware instant.

    Args:
        field: An event's ``start`` or ``end`` (``dateTime`` or all-day ``date``).
        zone: The zone an all-day date, or an offset-less date-time, is read in
            (the calendar's own, as Google does).

    Returns:
        The instant, or None when the field holds neither value or cannot be parsed.
    """
    raw = field.get("dateTime") or field.get("date")
    parsed = parse_iso(str(raw)) if raw else None
    if parsed is None:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=zone)


def event_span(event: dict[str, Any], zone: ZoneInfo) -> Span | None:
    """The [start, end) of an event (or a write body) in instants; None if it has no usable times.

    Args:
        event: The event or request body.
        zone: The calendar's zone (see :func:`field_instant`).

    Returns:
        The span, or None.
    """
    start = field_instant(event.get("start") or {}, zone)
    end = field_instant(event.get("end") or {}, zone)
    if start is None or end is None:
        return None
    return Span(start, end)


def blocking(events: Iterable[dict[str, Any]], own: OwnEvent | None = None) -> list[dict[str, Any]]:
    """The events that make their time busy.

    Args:
        events: Listed events.
        own: The event being written (never a conflict with itself).

    Returns:
        Those not cancelled, not marked free (``transparency: transparent``), not a
        working-location or birthday entry, not declined by the calendar's owner, and
        not the event being written. An all-day event that is busy (an API-made one
        without ``transparency``, or one the user set to busy, such as a vacation) blocks.
    """
    own = own or OwnEvent()
    return [
        e
        for e in events
        if e.get("status") != "cancelled"
        and e.get("transparency") != "transparent"
        and e.get("eventType") not in _NOT_BUSY_TYPES
        and not _declined_by_owner(e)
        and not own.matches(e)
    ]


def _declined_by_owner(event: dict[str, Any]) -> bool:
    return any(a.get("self") and a.get("responseStatus") == "declined" for a in event.get("attendees") or [])


async def calendars_to_check(svc: Any, target: str) -> list[tuple[str, str]]:
    """The calendars a new time must be free on: the target first, then the user's others.

    The others are those the user can write to and shows in their calendar list
    (their own and shared team calendars — not subscriptions such as holidays).

    Args:
        svc: The Calendar v3 service.
        target: The calendar being written.

    Returns:
        (calendar ID to list, label shown in a refusal; "" for the target) pairs.
    """
    request = svc.calendarList().list(minAccessRole="writer")
    result = await with_backoff(partial(request.execute, **_own_connection(request)))
    found: list[tuple[str, str]] = [(target, "")]
    for entry in result.get("items", []) if isinstance(result, dict) else []:
        cal_id = "primary" if entry.get("primary") else str(entry.get("id") or "")
        is_target = cal_id == target or entry.get("id") == target or (entry.get("primary") and target == "primary")
        if is_target or not cal_id or entry.get("deleted") or entry.get("hidden"):
            continue
        if entry.get("accessRole") not in _WRITABLE_ROLES or not entry.get("selected", False):
            continue
        found.append((cal_id, str(entry.get("summaryOverride") or entry.get("summary") or cal_id)))
        if len(found) > MAX_OTHER_CALENDARS:
            break
    return found


def _own_connection(request: Any) -> dict[str, Any]:
    """``execute`` arguments giving a request its own HTTP connection: the service's shared one
    (httplib2) is not thread-safe, the calendars are read concurrently, and a read the check
    stopped waiting for still runs in its thread."""
    from google_auth_httplib2 import AuthorizedHttp
    from googleapiclient.http import build_http

    shared = getattr(request, "http", None)
    if not isinstance(shared, AuthorizedHttp):
        return {}
    return {"http": AuthorizedHttp(shared.credentials, http=build_http())}


async def _listed(svc: Any, calendar_id: str, window: Span) -> tuple[list[dict[str, Any]], str, bool]:
    """Events on ``calendar_id`` overlapping ``window``, the calendar's zone, and whether that is all of them."""
    connection: dict[str, Any] | None = None
    events: list[dict[str, Any]] = []
    zone_name = ""
    token = ""
    for _page in range(MAX_LIST_PAGES):
        kw: dict[str, Any] = {
            "calendarId": calendar_id,
            "timeMin": window.start.isoformat(),
            "timeMax": window.end.isoformat(),
            "singleEvents": True,
            "orderBy": "startTime",
            "maxResults": _PAGE_SIZE,
        }
        if token:
            kw["pageToken"] = token
        request = svc.events().list(**kw)
        if connection is None:
            connection = _own_connection(request)
        result = await with_backoff(partial(request.execute, **connection))
        if not isinstance(result, dict):
            return events, zone_name, False
        events.extend(result.get("items", []))
        zone_name = zone_name or str(result.get("timeZone") or "")
        token = str(result.get("nextPageToken") or "")
        if not token:
            return events, zone_name, True
    return events, zone_name, False


async def find_conflicts(
    svc: Any,
    calendars: list[tuple[str, str]],
    spans: list[Span],
    own: OwnEvent,
    target_zone: ZoneInfo,
    timeout_s: float = CHECK_TIMEOUT_S,
) -> CheckResult:
    """Busy events on ``calendars`` overlapping any of ``spans``, read concurrently.

    Args:
        svc: The Calendar v3 service.
        calendars: (calendar ID, label) pairs, the target first, as from :func:`calendars_to_check`.
        spans: The new time(s) — one for a single event, one per occurrence for a series.
        own: The event being written.
        target_zone: The zone all-day events are read in when a calendar's own is unknown.
        timeout_s: When to stop waiting for calendars that have not answered.

    Returns:
        The conflicts, in calendar order then start time, at most ``MAX_CONFLICTS``, and
        whether every calendar was read completely.

    Raises:
        Exception: Reading the target calendar failed (the write would fail the same way);
            another calendar's failure only makes the check incomplete.
    """
    if not spans:
        return CheckResult([])
    window = Span(min(s.start for s in spans), max(s.end for s in spans))
    if window.end <= window.start:
        return CheckResult([])
    tasks = [asyncio.create_task(_listed(svc, calendar_id, window)) for calendar_id, _label in calendars]
    try:
        await asyncio.wait(tasks, timeout=max(timeout_s, 0.0))
    finally:
        for task in tasks:
            task.cancel()  # no-op for the finished ones
    found: list[Conflict] = []
    complete = True
    for task, (calendar_id, label) in zip(tasks, calendars, strict=True):
        if not task.done() or task.cancelled():
            logger.warning("Overlap check: calendar %s did not answer in time", calendar_id)
            complete = False
            continue
        error = task.exception()
        if error is not None:
            if not label:
                raise error
            logger.warning("Overlap check: calendar %s could not be read: %s", calendar_id, error)
            complete = False
            continue
        events, zone_name, all_read = task.result()
        if not all_read:
            logger.warning("Overlap check: calendar %s has more events than were read", calendar_id)
            complete = False
        zone = load_zone(zone_name) or target_zone
        for event in blocking(events, own):
            span = event_span(event, zone)
            if span is not None and any(span.overlaps(s) for s in spans):
                found.append(Conflict(event, label))
    return CheckResult(found[:MAX_CONFLICTS], complete)


async def series_spans(
    svc: Any, calendar_id: str, event_id: str, shift: timedelta, duration: timedelta | None, zone: ZoneInfo
) -> list[Span]:
    """The new times of a recurring series' upcoming occurrences after it is moved.

    Args:
        svc: The Calendar v3 service.
        calendar_id: The series' calendar.
        event_id: The series (master) event ID.
        shift: How far each occurrence's start moves (zero for a move between calendars).
        duration: Each occurrence's new length; None keeps each one's own.
        zone: The calendar's zone, for all-day occurrences.

    Returns:
        One span per occurrence from now on, within ``SERIES_HORIZON``, at most ``MAX_SERIES_INSTANCES``.
    """
    now = datetime.now(UTC)
    result = await with_backoff(
        lambda: (
            svc.events()
            .instances(
                calendarId=calendar_id,
                eventId=event_id,
                timeMin=now.isoformat(),
                timeMax=(now + SERIES_HORIZON).isoformat(),
                maxResults=MAX_SERIES_INSTANCES,
            )
            .execute()
        )
    )
    spans: list[Span] = []
    for occurrence in result.get("items", []) if isinstance(result, dict) else []:
        if occurrence.get("status") == "cancelled":
            continue
        span = event_span(occurrence, zone)
        if span is None:
            continue
        start = span.start + shift
        spans.append(Span(start, start + (duration if duration is not None else span.end - span.start)))
    return spans


def render_conflicts(
    conflicts: list[Conflict],
    zone: ZoneInfo,
    *,
    clock_zone: ZoneInfo | None = None,
    zone_label: str = CALENDAR_ZONE_LABEL,
    complete: bool = True,
) -> str:
    """The refusal the model gets instead of a write confirmation.

    Args:
        conflicts: What :func:`find_conflicts` found.
        zone: The zone times are shown in (the one the model's input was read in).
        clock_zone: The agent clock's zone, for the renderer's mismatch note.
        zone_label: What ``zone`` is (the calendar's, the configured fallback, ...).
        complete: False adds that there may be more overlaps.

    Returns:
        ``CONFLICT_MARKER`` and the colliding events (another calendar's named after the
        title), then what the model must do.
    """
    events = [
        {**c.event, "summary": f"{c.event.get('summary') or '(no title)'} [calendar: {c.calendar}]"}
        if c.calendar
        else c.event
        for c in conflicts
    ]
    listed = render_events(
        events,
        zone,
        header=f"{CONFLICT_MARKER} — the requested time overlaps {len(events)} existing event(s)",
        clock_zone=clock_zone,
        zone_label=zone_label,
    )
    return "\n".join([listed, *([] if complete else [INCOMPLETE_NOTE]), OVERLAP_INSTRUCTION])


def render_unchecked() -> str:
    """The refusal when nothing was found but the check was incomplete."""
    return f"{UNCHECKED_MARKER} for overlaps.\n{UNCHECKED_INSTRUCTION}"
