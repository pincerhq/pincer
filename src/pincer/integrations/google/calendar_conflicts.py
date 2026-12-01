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
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from pincer.core.clock import load_zone
from pincer.integrations.google.calendar_render import CALENDAR_ZONE_LABEL, render_events
from pincer.integrations.google.calendar_tz import parse_iso
from pincer.integrations.google.quota import with_backoff

if TYPE_CHECKING:
    from collections.abc import Iterable
    from zoneinfo import ZoneInfo

#: First words of a refused write (voice speech and the in-call gate key on it).
CONFLICT_MARKER = "NOT SAVED"
#: The most overlapping events listed in one refusal.
MAX_CONFLICTS = 10
#: The most calendars checked besides the target (the user's writable, visible ones).
MAX_OTHER_CALENDARS = 10
#: Pages of ``events.list`` read per calendar (250 events each) before giving up on the rest.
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
OVERLAP_RULE = (
    " If the new time overlaps an existing busy event (on any of the user's calendars), nothing is written "
    "and the collisions are returned: tell the user which events collide and ask how to proceed before "
    "calling again."
)
OVERLAP_INSTRUCTION = (
    "Tell the user about the overlap and ask whether to keep both, choose another time, or move the "
    "existing event. Only call again with allow_overlap=true after the user explicitly accepts the overlap."
)


#: One listed event in a refusal ("  <start> → <end> — <title> | extras"), as calendar_render writes it.
_LISTED_EVENT_RE = re.compile(r"^\s*(\S+)\s+→\s+(\S+)\s+—\s+(.*?)(?:\s+\|.*)?$")


def listed_conflicts(refusal: str) -> list[tuple[str, str]]:
    """The colliding events a refusal names, for callers that only have its text (voice).

    Args:
        refusal: A tool result starting with ``CONFLICT_MARKER``.

    Returns:
        (start as shown, title) per listed event.
    """
    return [(m.group(1), m.group(3).strip()) for m in map(_LISTED_EVENT_RE.match, refusal.splitlines()) if m]


@dataclass(frozen=True)
class Span:
    """A half-open time range [start, end) of aware instants."""

    start: datetime
    end: datetime

    def overlaps(self, other: Span) -> bool:
        return self.start < other.end and other.start < self.end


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
    result = await with_backoff(lambda: svc.calendarList().list(minAccessRole="writer").execute())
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


async def _listed(svc: Any, calendar_id: str, window: Span) -> tuple[list[dict[str, Any]], str]:
    """Events on ``calendar_id`` overlapping ``window`` (all pages, up to the cap) and the calendar's zone."""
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
        result = await with_backoff(svc.events().list(**kw).execute)
        if not isinstance(result, dict):
            break
        events.extend(result.get("items", []))
        zone_name = zone_name or str(result.get("timeZone") or "")
        token = str(result.get("nextPageToken") or "")
        if not token:
            break
    return events, zone_name


async def find_conflicts(
    svc: Any,
    calendars: list[tuple[str, str]],
    spans: list[Span],
    own: OwnEvent,
    target_zone: ZoneInfo,
) -> list[Conflict]:
    """Busy events on ``calendars`` overlapping any of ``spans``.

    Args:
        svc: The Calendar v3 service.
        calendars: (calendar ID, label) pairs, as from :func:`calendars_to_check`.
        spans: The new time(s) — one for a single event, one per occurrence for a series.
        own: The event being written.
        target_zone: The zone all-day events are read in when a calendar's own is unknown.

    Returns:
        The conflicts, in calendar order then start time, at most ``MAX_CONFLICTS``.
    """
    if not spans:
        return []
    window = Span(min(s.start for s in spans), max(s.end for s in spans))
    if window.end <= window.start:
        return []
    found: list[Conflict] = []
    for calendar_id, label in calendars:
        events, zone_name = await _listed(svc, calendar_id, window)
        zone = load_zone(zone_name) or target_zone
        for event in blocking(events, own):
            span = event_span(event, zone)
            if span is not None and any(span.overlaps(s) for s in spans):
                found.append(Conflict(event, label))
                if len(found) >= MAX_CONFLICTS:
                    return found
    return found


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
) -> str:
    """The refusal the model gets instead of a write confirmation.

    Args:
        conflicts: What :func:`find_conflicts` found.
        zone: The zone times are shown in (the one the model's input was read in).
        clock_zone: The agent clock's zone, for the renderer's mismatch note.
        zone_label: What ``zone`` is (the calendar's, the configured fallback, ...).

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
    return f"{listed}\n{OVERLAP_INSTRUCTION}"
