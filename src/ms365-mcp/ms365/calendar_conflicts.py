"""
Overlap guard for Outlook calendar writes (create, and update that changes the time).

Mirrors pincer's Google guard (``pincer.integrations.google.calendar_conflicts``;
this package cannot import it — pincer's ``tests/integrations/google/test_calendar_conflicts.py`` keeps the
model-facing wording identical). Before a write the tools look for busy events
overlapping the new time on every calendar the user can edit; if any blocks it,
nothing is written and the model gets the collisions, to ask the user first.

Times are compared as wall-clock times in the request's zone: Graph returns
event times in the zone named by the ``Prefer: outlook.timezone`` header, which
accepts IANA and Windows names alike, so no zone conversion happens here except
for offset-bearing input (see :func:`wall_clock`).

The check fails closed: when a calendar could not be read completely (a failed page,
or more than ``MAX_EVENTS_PER_CALENDAR`` events), the write is refused too
(``UNCHECKED_MARKER``), and the user is asked whether to book without it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ms365.graph_client import GraphAPIError

if TYPE_CHECKING:
    from ms365.graph_client import GraphClient

logger = logging.getLogger(__name__)

#: First words of a refused write (the same as pincer's Google tools).
CONFLICT_MARKER = "NOT SAVED"
#: How a refusal starts when no overlap was found but the check was incomplete.
UNCHECKED_MARKER = f"{CONFLICT_MARKER} — the calendars could not be fully checked"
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
MAX_CONFLICTS = 10
#: The most calendars checked besides the default one.
MAX_OTHER_CALENDARS = 10
#: The most events read per calendar (calendarView pages are followed up to this); more makes the
#: check incomplete.
MAX_EVENTS_PER_CALENDAR = 1000
#: How far ahead, and how many, occurrences of a moved recurring series are checked.
SERIES_HORIZON = timedelta(days=90)
MAX_SERIES_INSTANCES = 25
#: Widening of the query window: it is sent in UTC, the comparison is in the request's zone.
_ZONE_SLACK = timedelta(hours=14)
_SELECT = "id,subject,start,end,organizer,location,showAs,isCancelled,seriesMasterId,responseStatus,iCalUId"


@dataclass(frozen=True)
class Span:
    """A half-open wall-clock range [start, end) in the request's zone."""

    start: datetime
    end: datetime

    def overlaps(self, other: Span) -> bool:
        return self.start < other.end and other.start < self.end

    def within(self, other: Span) -> bool:
        return other.start <= self.start and self.end <= other.end


@dataclass(frozen=True)
class OwnEvent:
    """The event being written: its ID (and series ID) and its iCalUId (its copies)."""

    event_id: str = ""
    ical_uid: str = ""

    def matches(self, event: dict[str, Any]) -> bool:
        if self.ical_uid and event.get("iCalUId") == self.ical_uid:
            return True
        return bool(self.event_id) and self.event_id in (event.get("id"), event.get("seriesMasterId"))


@dataclass(frozen=True)
class CheckResult:
    """The (event, calendar label) pairs found, and whether every calendar was read completely."""

    conflicts: list[tuple[dict[str, Any], str]]
    complete: bool = True


def consent_given(value: object) -> bool:
    """Whether ``allow_overlap`` was really set: true, or the string ``"true"`` (as pincer's tools read it)."""
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def prefer_zone(zone: str) -> dict[str, str]:
    """The header that makes Graph return event times as wall-clock times in ``zone``."""
    return {"Prefer": f'outlook.timezone="{zone}"'}


def wall_clock(value: str, zone: str) -> datetime | None:
    """A requested time as a naive wall-clock time in ``zone``.

    Args:
        value: ISO 8601; offset-less means "in ``zone``" (as the tools send it to Graph).
        zone: The request's zone, IANA or Windows.

    Returns:
        The wall-clock time; None when ``value`` is unparseable, or carries an offset
        and ``zone`` is a Windows name this process cannot convert into.
    """
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed
    try:
        return parsed.astimezone(ZoneInfo(zone)).replace(tzinfo=None)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _event_span(event: dict[str, Any]) -> Span | None:
    """An event's times as returned under ``prefer_zone`` (naive, in that zone)."""
    try:
        start = datetime.fromisoformat(str((event.get("start") or {}).get("dateTime") or ""))
        end = datetime.fromisoformat(str((event.get("end") or {}).get("dateTime") or ""))
    except ValueError:
        return None
    return Span(start.replace(tzinfo=None), end.replace(tzinfo=None))


def blocks_time(event: dict[str, Any], own: OwnEvent) -> bool:
    """Whether a listed event makes its time busy: not free, cancelled, declined, or the event itself."""
    if event.get("isCancelled") or event.get("showAs") == "free":
        return False
    if (event.get("responseStatus") or {}).get("response") == "declined":
        return False
    return not own.matches(event)


async def calendar_paths(client: GraphClient) -> list[tuple[str, str]]:
    """(calendarView path, label) for the default calendar and the user's other editable ones."""
    paths: list[tuple[str, str]] = [("/me/calendarView", "")]
    calendars = await client.paginate(
        "/me/calendars", params={"$select": "id,name,isDefaultCalendar,canEdit"}, max_items=100
    )
    for cal in calendars:
        if cal.get("isDefaultCalendar") or not cal.get("canEdit") or not cal.get("id"):
            continue
        paths.append((f"/me/calendars/{cal['id']}/calendarView", str(cal.get("name") or cal["id"])))
        if len(paths) > MAX_OTHER_CALENDARS:
            break
    return paths


async def find_conflicts(client: GraphClient, spans: list[Span], zone: str, own: OwnEvent) -> CheckResult:
    """Busy events overlapping any of ``spans`` (wall-clock in ``zone``), with their calendar's label.

    Args:
        client: The Graph client.
        spans: The new time(s): one for an event, one per occurrence for a moved series.
        zone: The zone the spans are in (IANA or Windows).
        own: The event being written.

    Returns:
        (event, calendar label; "" for the default calendar) pairs, at most ``MAX_CONFLICTS``,
        and whether every calendar was read completely.
    """
    if not spans:
        return CheckResult([])
    lo, hi = min(s.start for s in spans), max(s.end for s in spans)
    if hi <= lo:
        return CheckResult([])
    # Sent offset-less (Graph reads it as UTC), widened so it covers the span in any zone.
    params = {
        "startDateTime": (lo - _ZONE_SLACK).isoformat(),
        "endDateTime": (hi + _ZONE_SLACK).isoformat(),
        "$orderby": "start/dateTime",
        "$top": "250",
        "$select": _SELECT,
    }
    found: list[tuple[dict[str, Any], str]] = []
    complete = True
    for path, label in await calendar_paths(client):
        try:
            events = await client.paginate(
                path, params=params, max_items=MAX_EVENTS_PER_CALENDAR + 1, headers=prefer_zone(zone)
            )
        except GraphAPIError as error:
            logger.warning("Overlap check: %s could not be read: %s", path, error.status_code)
            complete = False
            continue
        if len(events) > MAX_EVENTS_PER_CALENDAR:
            logger.warning("Overlap check: %s has more events than were read", path)
            complete = False
        for event in events:
            span = _event_span(event)
            if span is not None and blocks_time(event, own) and any(span.overlaps(s) for s in spans):
                found.append((event, label))
                if len(found) >= MAX_CONFLICTS:
                    return CheckResult(found, complete)
    return CheckResult(found, complete)


async def series_spans(
    client: GraphClient, event_id: str, shift: timedelta, duration: timedelta, zone: str
) -> list[Span]:
    """The new times of a series' upcoming occurrences once the series moves by ``shift``.

    Args:
        client: The Graph client.
        event_id: The series master's ID.
        shift: How far each occurrence's start moves.
        duration: Each occurrence's new length.
        zone: The zone the occurrences are read (and compared) in.

    Returns:
        One span per occurrence within ``SERIES_HORIZON``, at most ``MAX_SERIES_INSTANCES``.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    occurrences = await client.paginate(
        f"/me/events/{event_id}/instances",
        params={
            "startDateTime": now.isoformat(),
            "endDateTime": (now + SERIES_HORIZON).isoformat(),
            "$select": "start,end,isCancelled",
            "$top": str(MAX_SERIES_INSTANCES),
        },
        max_items=MAX_SERIES_INSTANCES,
        headers=prefer_zone(zone),
    )
    spans = []
    for occurrence in occurrences:
        span = _event_span(occurrence)
        if span is not None and not occurrence.get("isCancelled"):
            spans.append(Span(span.start + shift, span.start + shift + duration))
    return spans


def render_refusal(checked: CheckResult, zone: str, fmt_event: Any) -> str | None:
    """The refusal the model gets instead of a write confirmation; None when the time is free.

    Args:
        checked: What :func:`find_conflicts` found.
        zone: The zone the listed times are in.
        fmt_event: The tools' event formatter.

    Returns:
        ``CONFLICT_MARKER``, the colliding events (another calendar's tagged), and what to do;
        ``UNCHECKED_MARKER`` when none were found but the check was incomplete.
    """
    conflicts = checked.conflicts
    if not conflicts:
        return None if checked.complete else f"{UNCHECKED_MARKER} for overlaps.\n{UNCHECKED_INSTRUCTION}"
    listed = "\n\n".join(
        fmt_event({**e, "subject": f"{e.get('subject') or '(no title)'} [calendar: {label}]"} if label else e)
        for e, label in conflicts
    )
    header = f"{CONFLICT_MARKER} — the requested time overlaps {len(conflicts)} existing event(s) (times in {zone}):"
    return "\n".join([header, listed, *([] if checked.complete else [INCOMPLETE_NOTE]), OVERLAP_INSTRUCTION])
