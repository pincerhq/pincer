"""
Google Calendar tools — 12 tools for reading and managing calendar events.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from pincer.core.clock import CALL_TIMEZONE_KEY, load_zone
from pincer.integrations.google import calendar_writer
from pincer.integrations.google.calendar_conflicts import (
    ALLOW_OVERLAP_DESCRIPTION,
    ASK_FOR_TIME_RULE,
    CHECK_TIMEOUT_S,
    OVERLAP_RULE,
    OwnEvent,
    Span,
    calendars_to_check,
    event_span,
    find_conflicts,
    render_conflicts,
    render_unchecked,
    series_spans,
)
from pincer.integrations.google.calendar_render import (
    CALENDAR_ZONE_LABEL,
    CONFIGURED_ZONE_LABEL,
    EVENT_ZONE_LABEL,
    render_event_details,
    render_events,
    render_write,
    stored_zone_name,
    with_edit_hint,
)
from pincer.integrations.google.calendar_tz import (
    SOURCE_CALENDAR,
    clock_zone,
    is_date_only,
    local_day_span,
    localize,
    localize_bound,
    needs_zone,
    parse_bare_day,
    parse_iso,
    require_real_dates,
    resolver_for,
    rfc3339,
)
from pincer.integrations.google.models import fmt_list
from pincer.integrations.google.quota import with_backoff
from pincer.tools.approval import consent_given
from pincer.utils.csv_list import split_csv

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pincer.integrations.google.service_factory import GoogleServiceFactory
    from pincer.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

_UTC = ZoneInfo("UTC")

#: Google's ``sendUpdates`` values; anything else leaves the API default.
SEND_UPDATES_MODES = ("all", "externalOnly", "none")
KIND_CHANGE_MESSAGE = (
    "Moving an event between all-day and timed needs both a new start and a new end — "
    "pass end as well (a date for all-day, a time otherwise)."
)
ALL_DAY_CREATE_MESSAGE = (
    "An all-day event needs both start and end as dates (YYYY-MM-DD); a timed event needs both as date-times."
)
REVERSED_ALL_DAY_MESSAGE = (
    "An all-day event's end date is before its start. The end date is exclusive: "
    "pass the day after the last day (Nov 3 to Nov 5 -> end 2026-11-06)."
)
#: The all-day end rule in the create and update schemas' ``end`` descriptions (one wording for both).
ALL_DAY_END_RULE = (
    "For an all-day event the end date is EXCLUSIVE: pass the day after the last day (Nov 3 to Nov 5 -> end 2026-11-06)"
)
#: Appended when a same-turn re-call found the event but asked for other details (dedup covers
#: title and times only, so those details were dropped).
UNAPPLIED_NOTE = (
    " Not applied: {fields} differ from the existing event; call google__update_event with its ID to change them."
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _days_after(bound: str, days: int) -> str:
    """``bound`` plus ``days`` (an instant), or now plus ``days`` if it can't be parsed."""
    parsed = parse_iso(bound)
    return ((parsed or datetime.now(UTC)) + timedelta(days=days)).isoformat()


def _user_timezone(context: dict[str, Any] | None) -> str:
    """The per-user identity zone the agent put in the tool context ("" if none)."""
    return str((context or {}).get("timezone") or "")


def _call_zone(context: dict[str, Any] | None) -> ZoneInfo | None:
    """On a phone call, the call's (voice) zone the agent put in the tool context; else None."""
    return load_zone(str((context or {}).get(CALL_TIMEZONE_KEY) or ""))


async def _calendar_zone(
    factory: GoogleServiceFactory, svc: Any, calendar_id: str, context: dict[str, Any] | None
) -> ZoneInfo:
    zone, _label = await _labeled_zone(factory, svc, calendar_id, _user_timezone(context))
    return zone


async def _working_zone(
    factory: GoogleServiceFactory, svc: Any, calendar_id: str, context: dict[str, Any] | None
) -> tuple[ZoneInfo, str]:
    """The zone offset-less input is read in and times are shown in: the call's zone on a
    phone call (as the call prompt tells the model), else the calendar's (resolved) zone."""
    call = _call_zone(context)
    if call is not None:
        return call, CONFIGURED_ZONE_LABEL
    return await _labeled_zone(factory, svc, calendar_id, _user_timezone(context))


def _range(time_min: str, time_max: str, zone: ZoneInfo | None, *, defaults: bool) -> tuple[str, str]:
    """A list/search/free-busy range as RFC 3339 with offsets (Google 400s offset-less ones).

    ``zone`` must be the resolved zone whenever a bound lacks an offset. With
    ``defaults`` (list, free/busy) the start is now and a missing end is the
    whole local day for a bare-date start, else 7 days after the start — never
    "now + 7 days", which can land before a future start and return nothing.
    Without ``defaults`` (search) a missing bound stays missing. An impossible
    date or date-time is refused here too; the tools also check first, so the
    refusal comes before their zone lookup.
    """
    require_real_dates(time_min, time_max)

    def _bound(value: str, *, end: bool = False) -> str:
        return localize_bound(value, zone, end=end) if zone else rfc3339(value)

    start = time_min or (_now_iso() if defaults else "")
    t_min = _bound(start) if start else ""
    if time_max:
        t_max = _bound(time_max, end=True)
    elif not defaults:
        t_max = ""
    elif zone is not None and is_date_only(start):
        t_max = localize_bound(start, zone, end=True)
    else:
        t_max = _days_after(t_min, 7)
    return t_min, t_max


def _clock(context: dict[str, Any] | None) -> ZoneInfo:
    """The agent clock zone for this user (for the renderer's mismatch note); on a call, the call's zone."""
    return _call_zone(context) or clock_zone(_user_timezone(context))


async def _labeled_zone(
    factory: GoogleServiceFactory, svc: Any, calendar_id: str, user_timezone: str
) -> tuple[ZoneInfo, str]:
    """The resolved zone plus what it is — the calendar's own, or the configured fallback."""
    zone, source = await resolver_for(factory).resolve(svc, calendar_id, user_timezone)
    return zone, CALENDAR_ZONE_LABEL if source == SOURCE_CALENDAR else CONFIGURED_ZONE_LABEL


# ── Tool implementations ──────────────────────────────────────────────────────


async def google__list_calendars(factory: GoogleServiceFactory) -> str:
    """List all calendars in the account."""
    svc = await factory.get("calendar")
    result = await with_backoff(lambda: svc.calendarList().list().execute())
    cals = result.get("items", [])
    if not cals:
        return "No calendars found."
    lines = [f"  {c.get('summary', '?')} (id={c['id']}, tz={c.get('timeZone', '?')})" for c in cals]
    return fmt_list(lines, header=f"{len(lines)} calendar(s):")


@dataclass(frozen=True)
class EventPage:
    """Events of one list call, with the zone and RFC 3339 range they were read in."""

    events: list[dict[str, Any]]
    zone: ZoneInfo
    zone_label: str
    time_min: str
    time_max: str
    more: bool


async def fetch_events(
    factory: GoogleServiceFactory,
    calendar_id: str = "primary",
    time_min: str = "",
    time_max: str = "",
    max_results: int = 50,
    user_timezone: str = "",
    working_zone: ZoneInfo | None = None,
) -> EventPage:
    """Structured events in a range — the one list path behind the list tool, briefing and reminder.

    Bounds follow ``_range`` with defaults (offset-less ones read in the
    calendar's zone, or ``working_zone`` when given; a bare date alone is
    that whole local day). An impossible date or time is refused before Google is asked.
    """
    require_real_dates(time_min, time_max)
    svc = await factory.get("calendar")
    if working_zone is not None:
        zone, label = working_zone, CONFIGURED_ZONE_LABEL
    else:
        zone, label = await _labeled_zone(factory, svc, calendar_id, user_timezone)
    t_min, t_max = _range(time_min, time_max, zone, defaults=True)
    result = await with_backoff(
        lambda: (
            svc.events()
            .list(
                calendarId=calendar_id,
                timeMin=t_min,
                timeMax=t_max,
                singleEvents=True,
                orderBy="startTime",
                maxResults=max_results,
            )
            .execute()
        )
    )
    return EventPage(
        events=result.get("items", []),
        zone=zone,
        zone_label=label,
        time_min=t_min,
        time_max=t_max,
        more=bool(result.get("nextPageToken")),
    )


async def calendar_today(
    factory: GoogleServiceFactory,
    calendar_id: str = "primary",
    user_timezone: str = "",
    now: datetime | None = None,
) -> date:
    """Today's date in the calendar's own zone (not the deployment clock's)."""
    svc = await factory.get("calendar")
    zone, _label = await _labeled_zone(factory, svc, calendar_id, user_timezone)
    return (now or datetime.now(UTC)).astimezone(zone).date()


async def google__list_events(
    factory: GoogleServiceFactory,
    calendar_id: str = "primary",
    time_min: str = "",
    time_max: str = "",
    max_results: int = 50,
    context: dict[str, Any] | None = None,
) -> str:
    """List calendar events in a date range (default: now + 7 days; a bare date alone = that day)."""
    page = await fetch_events(
        factory, calendar_id, time_min, time_max, max_results, _user_timezone(context), _call_zone(context)
    )
    first, last = local_day_span(page.time_min, page.time_max, page.zone)
    span = first if first == last else f"{first} – {last}"
    if not page.events:
        return f"No events on {first}." if first == last else f"No events between {first} and {last}."
    listed = render_events(
        page.events,
        page.zone,
        header=f"{len(page.events)} event(s) ({span})",
        clock_zone=_clock(context),
        zone_label=page.zone_label,
        more=page.more,
    )
    return with_edit_hint(listed, context)


async def google__get_event(
    factory: GoogleServiceFactory,
    event_id: str,
    calendar_id: str = "primary",
    context: dict[str, Any] | None = None,
) -> str:
    """Get full event details, times in the calendar's zone (on a call, the call's)."""
    svc = await factory.get("calendar")
    event = await with_backoff(lambda: svc.events().get(calendarId=calendar_id, eventId=event_id).execute())
    zone, label = await _working_zone(factory, svc, calendar_id, context)
    details = render_event_details(event, zone, clock_zone=_clock(context), zone_label=label)
    return with_edit_hint(details, context)


async def google__search_events(
    factory: GoogleServiceFactory,
    query: str,
    calendar_id: str = "primary",
    max_results: int = 20,
    time_min: str = "",
    time_max: str = "",
    context: dict[str, Any] | None = None,
) -> str:
    """Search calendar events by text query, optionally within a date range."""
    require_real_dates(time_min, time_max)
    svc = await factory.get("calendar")
    zone, label = await _working_zone(factory, svc, calendar_id, context)
    t_min, t_max = _range(time_min, time_max, zone, defaults=False)
    kw: dict[str, Any] = {
        "calendarId": calendar_id,
        "q": query,
        "singleEvents": True,
        "orderBy": "startTime",
        "maxResults": max_results,
    }
    if t_min:
        kw["timeMin"] = t_min
    if t_max:
        kw["timeMax"] = t_max
    result = await with_backoff(lambda: svc.events().list(**kw).execute())
    events = result.get("items", [])
    if not events:
        return f"No events found for: {query}"
    found = render_events(
        events, zone, header=f"Found {len(events)} event(s)", clock_zone=_clock(context), zone_label=label
    )
    return with_edit_hint(found, context)


async def google__check_freebusy(
    factory: GoogleServiceFactory,
    emails: str,
    time_min: str = "",
    time_max: str = "",
    context: dict[str, Any] | None = None,
) -> str:
    """Check free/busy status for one or more email addresses.

    Offset-less bounds are read in the user's own (primary) calendar zone (on a call, the call's).
    """
    require_real_dates(time_min, time_max)
    svc = await factory.get("calendar")
    zone = (
        (await _working_zone(factory, svc, "primary", context))[0]
        if needs_zone(time_min) or needs_zone(time_max)
        else None
    )
    t_min, t_max = _range(time_min, time_max, zone, defaults=True)
    items = [{"id": e} for e in split_csv(emails)]
    body: dict[str, Any] = {"timeMin": t_min, "timeMax": t_max, "items": items}
    result = await with_backoff(lambda: svc.freebusy().query(body=body).execute())
    calendars = result.get("calendars", {})
    lines = []
    for cal_id, cal_data in calendars.items():
        busy_slots = cal_data.get("busy", [])
        if busy_slots:
            slot_strs = [f"    {s['start']} → {s['end']}" for s in busy_slots]
            lines.append(f"{cal_id}: BUSY at:")
            lines.extend(slot_strs)
        else:
            lines.append(f"{cal_id}: FREE")
    return "\n".join(lines) if lines else "No free/busy data returned."


class _CalendarZones:
    """A write's calendar and its zones, each resolved at most once: the working zone
    (offset-less input is read in it) and the calendar's own (kept by an event without a
    stored zone; all-day dates are read in it). Off a call they are the same lookup."""

    def __init__(
        self, factory: GoogleServiceFactory, svc: Any, calendar_id: str, context: dict[str, Any] | None
    ) -> None:
        self.svc = svc
        self.calendar_id = calendar_id
        self.context = context
        self._args = (factory, svc, calendar_id)
        self._working: tuple[ZoneInfo, str] | None = None
        self._calendar: ZoneInfo | None = None

    async def working(self) -> tuple[ZoneInfo, str]:
        if self._working is None:
            self._working = await _working_zone(*self._args, self.context)
        return self._working

    @property
    def known_calendar_zone(self) -> ZoneInfo | None:
        """The calendar's zone if already resolved (no lookup)."""
        return self._calendar

    async def calendar(self) -> ZoneInfo:
        if self._calendar is None:
            if _call_zone(self.context) is None:
                self._calendar = (await self.working())[0]
            else:
                self._calendar = await _calendar_zone(*self._args, self.context)
        return self._calendar


async def _write_zone(
    factory: GoogleServiceFactory,
    svc: Any,
    calendar_id: str,
    context: dict[str, Any] | None,
    given: str,
) -> tuple[str, ZoneInfo | None]:
    """The ``timeZone`` to send with a start/end, and the zone to localize in.

    A given zone name (the caller's) wins; otherwise the working zone (the
    call's on a phone call, else the resolver's). An unknown given name is
    still sent as is (Google reports it) but cannot localize anything.
    """
    if given.strip():
        return given.strip(), load_zone(given)
    zone, _label = await _working_zone(factory, svc, calendar_id, context)
    return zone.key, zone


async def _confirmation_zone(
    factory: GoogleServiceFactory,
    svc: Any,
    calendar_id: str,
    context: dict[str, Any] | None,
    saved: dict[str, Any],
    given: str,
    working: Callable[[], Awaitable[tuple[ZoneInfo, str]]] | None = None,
) -> tuple[ZoneInfo, str]:
    """The zone a write confirmation shows: the one offset-less input was read in.

    When the caller set a zone and Google stored exactly that one (Google's
    STORED copy decides), it is shown as the event's zone, without a calendar
    lookup (the voice booking path). Otherwise the working zone is shown — the
    calendar's, or the call's on a phone call — so "15:00" after a list in that
    zone is confirmed as 15:00; the renderer names a differing stored zone.
    """
    own = load_zone(stored_zone_name(saved))
    given_zone = load_zone(given) if given.strip() else None
    if own is not None and given_zone is not None and own.key == given_zone.key:
        return own, EVENT_ZONE_LABEL
    if working is not None:
        return await working()
    return await _working_zone(factory, svc, calendar_id, context)


async def google__create_event(
    factory: GoogleServiceFactory,
    summary: str,
    start: str,
    end: str,
    calendar_id: str = "primary",
    description: str = "",
    location: str = "",
    attendees: str = "",
    timezone: str = "",
    add_meet_link: bool = False,
    meet_link: str = "",
    send_updates: str = "",
    idempotency_key: str = "",
    allow_overlap: bool = False,
    context: dict[str, Any] | None = None,
) -> str:
    """Create a new calendar event, optionally with a Google Meet link.

    send_updates: 'all' | 'externalOnly' | 'none' — whether Google emails
        invitations to attendees (empty = API default, none).
    idempotency_key: replaces the chat turn's ID as the dedup seed of the
        client-supplied event ID, so the same key with the same details finds
        the existing event across turns (safe retries; see calendar_writer).
        Also stored as the private extended property ``pincer_key``.

    Offset-less start/end are read in ``timezone`` when given, else in the
    calendar's own zone (see calendar_tz; on a call, the call's zone, which is
    then also the event's stored zone); offset-bearing ones pass unchanged.
    Two bare dates make an all-day event. Google's end date is exclusive (the
    schema tells the model to pass the day after the last day); an end equal to
    the start means that one day, an end before it is refused.

    Unless ``allow_overlap``, a span overlapping busy events on the calendar is
    not written: the collisions are returned for the model to ask the user about.
    """
    require_real_dates(start, end)
    if is_date_only(start) != is_date_only(end):
        raise ValueError(ALL_DAY_CREATE_MESSAGE)
    all_day = _all_day_span(start, end) if is_date_only(start) else None
    svc = await factory.get("calendar")

    body: dict[str, Any] = {
        "summary": summary,
        **(all_day or await _timed_span(factory, svc, calendar_id, context, start, end, timezone)),
    }
    if idempotency_key:
        # Not used for dedup any more (the client-supplied ID is); kept as a
        # trace marker linking the event to the booking task in Google's UI/API.
        body["extendedProperties"] = {"private": {"pincer_key": idempotency_key}}
    if description:
        body["description"] = description
    if location:
        body["location"] = location
    elif meet_link:
        # Embed the existing Meet link as the location so it shows in calendar
        body["location"] = meet_link
    if attendees:
        body["attendees"] = [{"email": e} for e in split_csv(attendees)]

    conf_data_version = 0
    if add_meet_link and not meet_link:
        # Ask Calendar API to create a new Meet conference
        body["conferenceData"] = {
            "createRequest": {
                "requestId": str(uuid.uuid4()),
                "conferenceSolutionKey": {"type": "hangoutsMeet"},
            }
        }
        conf_data_version = 1

    insert_kw: dict[str, Any] = {}
    if conf_data_version:
        insert_kw["conferenceDataVersion"] = conf_data_version
    send_mode = send_updates.strip()
    if send_mode in SEND_UPDATES_MODES:
        insert_kw["sendUpdates"] = send_mode

    seed = _dedup_seed(idempotency_key, context)
    if not consent_given(allow_overlap):
        zones = _CalendarZones(factory, svc, calendar_id, context)
        span = await _span_of(zones, body)
        # A dedup re-call finds its own event (one of its client IDs) — not a conflict.
        own = OwnEvent(ids=frozenset(calendar_writer.candidate_event_ids(seed, calendar_id, body)))
        refusal = await _overlap_refusal(zones, [span] if span else [], own)
        if refusal:
            return refusal

    outcome = await calendar_writer.create(
        svc,
        calendar_id,
        body,
        seed=seed,
        trace=calendar_writer.Trace.from_context(context),
        **insert_kw,
    )
    created = outcome.event

    extra = ""
    if meet_link:
        extra = f"Meet link: {meet_link}"
    elif add_meet_link:
        uri = created.get("conferenceData", {}).get("entryPoints", [{}])[0].get("uri", "")
        if uri:
            extra = f"Meet link: {uri}"

    shown, label = await _confirmation_zone(factory, svc, calendar_id, context, created, timezone)
    title = created.get("summary", summary)
    headline = (
        f"Event already created: '{title}' (it already exists — not duplicated)"
        if outcome.existed
        else f"Event created: '{title}'"
    )
    # Found rather than written (a 409, or a lookup after a reset insert): it may lack this call's details.
    unapplied = _unapplied_fields(body, created) if outcome.existed or outcome.recovered else []
    if unapplied:
        headline += UNAPPLIED_NOTE.format(fields=", ".join(unapplied))
    return render_write(
        headline,
        created,
        shown,
        clock_zone=_clock(context),
        zone_label=label,
        extra=extra,
    )


def _all_day_span(start: str, end: str) -> dict[str, dict[str, Any]]:
    """The ``start``/``end`` fields of an all-day event from two bare dates (create and update).

    Google's end date is exclusive: an end equal to the start means that one day
    (sent as start+1; Google refuses an empty range), and an end before the start
    is refused before anything is written (a model mistake, not "that one day").
    """
    first, last = parse_bare_day(start), parse_bare_day(end)
    if last < first:
        raise ValueError(REVERSED_ALL_DAY_MESSAGE)
    return {"start": {"date": first.isoformat()}, "end": {"date": max(last, first + timedelta(days=1)).isoformat()}}


async def _timed_span(
    factory: GoogleServiceFactory,
    svc: Any,
    calendar_id: str,
    context: dict[str, Any] | None,
    start: str,
    end: str,
    timezone: str,
) -> dict[str, dict[str, Any]]:
    """The ``start``/``end`` fields of a new timed event: zoned date-times."""
    tz_name, zone = await _write_zone(factory, svc, calendar_id, context, timezone)
    return {
        "start": {"dateTime": localize(start, zone) if zone else rfc3339(start), "timeZone": tz_name},
        "end": {"dateTime": localize(end, zone) if zone else rfc3339(end), "timeZone": tz_name},
    }


def _unapplied_fields(requested: dict[str, Any], existing: dict[str, Any]) -> list[str]:
    """Details a deduplicated create asked for that the existing event does not have."""
    fields: list[str] = []
    for key in ("description", "location"):
        if key in requested and requested[key] != existing.get(key, ""):
            fields.append(key)
    if "attendees" in requested:
        wanted = {a["email"].lower() for a in requested["attendees"]}
        if wanted != {str(a.get("email", "")).lower() for a in existing.get("attendees") or []}:
            fields.append("attendees")
    if "conferenceData" in requested and not existing.get("conferenceData"):
        fields.append("Google Meet link")
    return fields


async def _span_of(zones: _CalendarZones, body: dict[str, Any]) -> Span | None:
    """The [start, end) a body or stored event occupies. Timed bounds carry offsets once
    localized, so this costs no zone lookup; all-day dates (and an offset-less time, left by
    an unknown zone name) are read in the calendar's own zone, as Google does."""
    values = [
        str((body.get(key) or {}).get("dateTime") or (body.get(key) or {}).get("date") or "")
        for key in ("start", "end")
    ]
    needs_calendar = any(is_date_only(v) or needs_zone(v) for v in values)
    return event_span(body, await zones.calendar() if needs_calendar else _UTC)


def _own(event_id: str, event: dict[str, Any]) -> OwnEvent:
    """An existing event as the one being written: its ID, and its iCalUID (copies, occurrences)."""
    uid = str(event.get("iCalUID") or "")
    return OwnEvent(ids=frozenset({event_id}), ical_uids=frozenset({uid}) if uid else frozenset())


async def _new_spans(zones: _CalendarZones, event_id: str, before: dict[str, Any], after: dict[str, Any]) -> list[Span]:
    """The time an update newly takes: the event's new span, or for a moved recurring series
    the new span of each upcoming occurrence (each shifted as the series' first one is).

    Empty when it takes none: the same times sent again, or a single event only shortened.
    What it overlaps there it overlapped already, and the user is not asked twice.
    """
    span = await _span_of(zones, after)
    old = await _span_of(zones, before)
    if span is None or span == old:
        return []
    if not after.get("recurrence"):
        return [] if old is not None and span.within(old) else [span]
    if old is None:
        return [span]
    return await series_spans(
        zones.svc, zones.calendar_id, event_id, span.start - old.start, span.end - span.start, await zones.calendar()
    )


async def _overlap_refusal(
    zones: _CalendarZones, spans: list[Span], own: OwnEvent, *, other_calendars: bool = True
) -> str | None:
    """The refusal for ``spans`` overlapping busy events, or for a check that could not be
    completed; None when the time is free.

    Checked on the target calendar and, with ``other_calendars``, on the user's other
    writable calendars (``calendars_to_check``), all within ``CHECK_TIMEOUT_S``.
    """
    if not spans:
        return None
    started = time.monotonic()
    calendars = [(zones.calendar_id, "")]
    if other_calendars:
        try:
            calendars = await asyncio.wait_for(
                calendars_to_check(zones.svc, zones.calendar_id), timeout=CHECK_TIMEOUT_S
            )
        except TimeoutError:
            logger.warning("Overlap check: the calendar list did not answer in time")
            return render_unchecked()
    remaining = CHECK_TIMEOUT_S - (time.monotonic() - started)
    checked = await find_conflicts(
        zones.svc, calendars, spans, own, zones.known_calendar_zone or _UTC, timeout_s=remaining
    )
    if not checked.conflicts:
        return None if checked.complete else render_unchecked()
    zone, label = await zones.working()
    return render_conflicts(
        checked.conflicts, zone, clock_zone=_clock(zones.context), zone_label=label, complete=checked.complete
    )


def _dedup_seed(idempotency_key: str, context: dict[str, Any] | None) -> str:
    """The create dedup seed: the explicit key, else this chat turn's ID. Outside any
    turn (no context) a fresh seed still keeps the retry wrapper's resends safe."""
    return idempotency_key or str((context or {}).get("turn_id") or "") or uuid.uuid4().hex


def _end_keeping_duration(
    old_start: dict[str, Any], old_end: dict[str, Any], new_start: dict[str, Any], caller_zone: str = ""
) -> dict[str, Any]:
    """The end that keeps the event's stored duration after its start moves.

    Without this, "move it to 17:00" on a 10:00–11:00 event would send
    17:00–11:00, which Google rejects as an empty range. The duration is kept
    in WALL-CLOCK time of the start's zone (Fri 09:00 → Mon 09:00 stays
    "Monday 09:00" across a DST change, as in Google's own UI), and the end
    keeps its own stored zone (a Kyiv → New York flight still lands in New
    York time) unless the caller named a zone for this update. A wall-clock
    end that falls in the repeated fall-back hour takes its first occurrence
    (fold=0, still summer time); one in the skipped spring-forward hour shifts
    forward by the gap, as calendar_tz.localize does.
    """
    if "date" in new_start:
        if not (old_start.get("date") and old_end.get("date")):
            raise ValueError(KIND_CHANGE_MESSAGE)
        days = date.fromisoformat(old_end["date"]) - date.fromisoformat(old_start["date"])
        return {"date": (parse_bare_day(new_start["date"]) + days).isoformat()}
    if not (old_start.get("dateTime") and old_end.get("dateTime")):
        raise ValueError(KIND_CHANGE_MESSAGE)
    was_start, was_end = parse_iso(old_start["dateTime"]), parse_iso(old_end["dateTime"])
    starts = parse_iso(new_start["dateTime"])
    if was_start is None or was_end is None or starts is None or starts.tzinfo is None:
        raise ValueError(f"Could not read the new start {new_start.get('dateTime')!r}; pass end as well.")
    start_zone = load_zone(stored_zone_name({"start": new_start}))
    if start_zone is not None:
        wall = was_end.astimezone(start_zone).replace(tzinfo=None) - was_start.astimezone(start_zone).replace(
            tzinfo=None
        )
        moved = (starts.astimezone(start_zone).replace(tzinfo=None) + wall).replace(tzinfo=start_zone)
    else:
        moved = starts + (was_end - was_start)
    end_name = (
        caller_zone.strip() or stored_zone_name({"end": old_end}, "end") or stored_zone_name({"start": new_start})
    )
    end_zone = load_zone(end_name) if end_name else None
    end: dict[str, Any] = {"dateTime": (moved.astimezone(end_zone) if end_zone else moved).isoformat()}
    if end_name:
        end["timeZone"] = end_name
    return end


async def google__update_event(
    factory: GoogleServiceFactory,
    event_id: str,
    calendar_id: str = "primary",
    summary: str = "",
    start: str = "",
    end: str = "",
    description: str = "",
    location: str = "",
    timezone: str = "",
    allow_overlap: bool = False,
    context: dict[str, Any] | None = None,
) -> str:
    """Update fields on an existing calendar event.

    Offset-less start/end are read in ``timezone`` when given, else in the
    zone list/search/get show times in (the calendar's; on a call, the call's); the event keeps
    its own stored ``timeZone`` unless ``timezone`` is given. A bare date moves an
    all-day event; two bare dates follow create's all-day rules (_all_day_span), and so
    does a bare end alone on an all-day event (against its stored start).
    Given only a new start, the end moves with it (the stored duration is kept);
    given only a new end, the start stays. An impossible date or time is refused
    before the event is read; a reversed all-day range after it, before any write.
    A new time overlapping other busy events is refused unless ``allow_overlap`` (as on create).
    """
    require_real_dates(start, end)
    svc = await factory.get("calendar")
    event = await with_backoff(lambda: svc.events().get(calendarId=calendar_id, eventId=event_id).execute())
    # The one all-day decision: two bare dates, or a lone bare end against a stored all-day start.
    span_start = start
    if not span_start and is_date_only(end):
        span_start = str((event.get("start") or {}).get("date") or "")
    all_day = _all_day_span(span_start, end) if is_date_only(span_start) and is_date_only(end) else None
    if summary:
        event["summary"] = summary
    if description:
        event["description"] = description
    if location:
        event["location"] = location
    before = {"start": dict(event.get("start") or {}), "end": dict(event.get("end") or {})}
    zones = _CalendarZones(factory, svc, calendar_id, context)
    changed: dict[str, dict[str, Any]] = dict(all_day or {})
    for key, value in (("start", start), ("end", end)):
        if not value or key in changed:
            continue
        if is_date_only(value):
            changed[key] = {"date": parse_bare_day(value).isoformat()}
            continue
        # Read in the zone the times were shown in (or the caller's); keep the event's own zone.
        if timezone.strip():
            zone: ZoneInfo | None = load_zone(timezone)
        else:
            zone, _label = await zones.working()
        kept_zone = timezone.strip() or stored_zone_name(event, key) or (await zones.calendar()).key
        changed[key] = {"dateTime": localize(value, zone) if zone else rfc3339(value), "timeZone": kept_zone}
    if "start" in changed and "end" not in changed:
        changed["end"] = _end_keeping_duration(
            event.get("start") or {}, event.get("end") or {}, changed["start"], timezone
        )
    event.update(changed)
    if ("date" in (event.get("start") or {})) != ("date" in (event.get("end") or {})):
        # A mixed all-day/timed body is a raw 400 from Google; say what to do instead.
        raise ValueError(KIND_CHANGE_MESSAGE)
    if changed and not consent_given(allow_overlap):
        refusal = await _overlap_refusal(zones, await _new_spans(zones, event_id, before, event), _own(event_id, event))
        if refusal:
            return refusal
    updated = await calendar_writer.update(
        svc, calendar_id, event_id, event, trace=calendar_writer.Trace.from_context(context)
    )
    shown, label = await _confirmation_zone(factory, svc, calendar_id, context, updated, timezone, zones.working)
    return render_write(
        f"Event updated: '{updated.get('summary', '')}'",
        updated,
        shown,
        clock_zone=_clock(context),
        zone_label=label,
    )


async def google__delete_event(
    factory: GoogleServiceFactory,
    event_id: str,
    calendar_id: str = "primary",
    context: dict[str, Any] | None = None,
) -> str:
    """Delete (cancel) a calendar event."""
    svc = await factory.get("calendar")
    gone = await calendar_writer.delete(svc, calendar_id, event_id, trace=calendar_writer.Trace.from_context(context))
    return f"Event {event_id} was already deleted." if gone else f"Event {event_id} deleted."


async def google__move_event(
    factory: GoogleServiceFactory,
    event_id: str,
    destination_calendar_id: str,
    source_calendar_id: str = "primary",
    allow_overlap: bool = False,
    context: dict[str, Any] | None = None,
) -> str:
    """Move an event to a different calendar.

    Unless ``allow_overlap``, a move onto a calendar where the event (or, for a series,
    one of its upcoming occurrences) overlaps busy events is refused, as on create.
    """
    svc = await factory.get("calendar")
    if not consent_given(allow_overlap):
        event = await with_backoff(lambda: svc.events().get(calendarId=source_calendar_id, eventId=event_id).execute())
        source = _CalendarZones(factory, svc, source_calendar_id, context)
        if event.get("recurrence"):
            spans = await series_spans(svc, source_calendar_id, event_id, timedelta(0), None, await source.calendar())
        else:
            span = await _span_of(source, event)
            spans = [span] if span else []
        destination = _CalendarZones(factory, svc, destination_calendar_id, context)
        refusal = await _overlap_refusal(destination, spans, _own(event_id, event), other_calendars=False)
        if refusal:
            return refusal
    result = await calendar_writer.move(
        svc,
        source_calendar_id,
        event_id,
        destination_calendar_id,
        trace=calendar_writer.Trace.from_context(context),
    )
    return f"Event {event_id} moved to {destination_calendar_id} (new id={result['id']})"


async def google__accept_event(
    factory: GoogleServiceFactory,
    event_id: str,
    calendar_id: str = "primary",
    context: dict[str, Any] | None = None,
) -> str:
    """Accept a calendar invitation."""
    svc = await factory.get("calendar")
    event = await with_backoff(lambda: svc.events().get(calendarId=calendar_id, eventId=event_id).execute())
    # Update self in attendees list
    profile = await with_backoff(lambda: svc.calendarList().get(calendarId=calendar_id).execute())
    self_email = profile.get("id", "")
    for att in event.get("attendees", []):
        if att.get("self") or att.get("email") == self_email:
            att["responseStatus"] = "accepted"
    await calendar_writer.patch(
        svc,
        calendar_id,
        event_id,
        {"attendees": event.get("attendees", [])},
        op="accept",
        trace=calendar_writer.Trace.from_context(context),
    )
    return f"Accepted event: {event.get('summary', event_id)}"


async def google__decline_event(
    factory: GoogleServiceFactory,
    event_id: str,
    calendar_id: str = "primary",
    context: dict[str, Any] | None = None,
) -> str:
    """Decline a calendar invitation."""
    svc = await factory.get("calendar")
    event = await with_backoff(lambda: svc.events().get(calendarId=calendar_id, eventId=event_id).execute())
    for att in event.get("attendees", []):
        if att.get("self"):
            att["responseStatus"] = "declined"
    await calendar_writer.patch(
        svc,
        calendar_id,
        event_id,
        {"attendees": event.get("attendees", [])},
        op="decline",
        trace=calendar_writer.Trace.from_context(context),
    )
    return f"Declined event: {event.get('summary', event_id)}"


async def google__add_google_meet(
    factory: GoogleServiceFactory,
    event_id: str,
    calendar_id: str = "primary",
    context: dict[str, Any] | None = None,
) -> str:
    """Add a Google Meet link to an existing event."""
    svc = await factory.get("calendar")
    body = {
        "conferenceData": {
            "createRequest": {
                "requestId": str(uuid.uuid4()),
                "conferenceSolutionKey": {"type": "hangoutsMeet"},
            }
        }
    }
    updated = await calendar_writer.patch(
        svc,
        calendar_id,
        event_id,
        body,
        op="add_meet",
        trace=calendar_writer.Trace.from_context(context),
        conferenceDataVersion=1,
    )
    meet_link = updated.get("conferenceData", {}).get("entryPoints", [{}])[0].get("uri", "pending")
    return f"Google Meet added to event {event_id}: {meet_link}"


# ── Registry ──────────────────────────────────────────────────────────────────


def register_calendar_tools(registry: ToolRegistry, factory: GoogleServiceFactory) -> int:
    """Register all 12 Calendar tools. Returns count."""

    def _h(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        async def wrapper(**kwargs):  # type: ignore[no-untyped-def]
            return await fn(factory, **kwargs)

        return wrapper

    registry.register(
        name="google__list_calendars",
        description="List all Google Calendars in the account.",
        handler=_h(google__list_calendars),
        parameters={"type": "object", "properties": {}, "required": []},
    )
    registry.register(
        name="google__list_events",
        description=(
            "List calendar events in a date range (default: next 7 days). "
            "Times without a UTC offset are read in the calendar's timezone."
        ),
        handler=_h(google__list_events),
        parameters={
            "type": "object",
            "properties": {
                "calendar_id": {"type": "string", "default": "primary"},
                "time_min": {
                    "type": "string",
                    "description": "ISO 8601 start, or a date for that whole local day (default: now)",
                    "default": "",
                },
                "time_max": {
                    "type": "string",
                    "description": "ISO 8601 end, or a date to include that whole local day "
                    "(default: the start's whole day when the start is a bare date, else start + 7 days)",
                    "default": "",
                },
                "max_results": {"type": "integer", "default": 50},
            },
            "required": [],
        },
    )
    registry.register(
        name="google__get_event",
        description="Get full details of a calendar event by ID.",
        handler=_h(google__get_event),
        parameters={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "calendar_id": {"type": "string", "default": "primary"},
            },
            "required": ["event_id"],
        },
    )
    registry.register(
        name="google__search_events",
        description=(
            "Search calendar events by text (title, description, location), optionally within a date range. "
            "Times without a UTC offset are read in the calendar's timezone."
        ),
        handler=_h(google__search_events),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "calendar_id": {"type": "string", "default": "primary"},
                "max_results": {"type": "integer", "default": 20},
                "time_min": {
                    "type": "string",
                    "description": "Optional ISO 8601 start, or a date for that whole local day",
                    "default": "",
                },
                "time_max": {
                    "type": "string",
                    "description": "Optional ISO 8601 end, or a date to include that whole local day",
                    "default": "",
                },
            },
            "required": ["query"],
        },
    )
    registry.register(
        name="google__check_freebusy",
        description=(
            "Check free/busy status for one or more people by email (comma-separated). "
            "Times without a UTC offset are read in your primary calendar's timezone."
        ),
        handler=_h(google__check_freebusy),
        parameters={
            "type": "object",
            "properties": {
                "emails": {"type": "string", "description": "Comma-separated email addresses"},
                "time_min": {"type": "string", "description": "ISO 8601 start (default: now)", "default": ""},
                "time_max": {
                    "type": "string",
                    "description": "ISO 8601 end (default: the start's whole day when the start is a bare date, "
                    "else start + 7 days)",
                    "default": "",
                },
            },
            "required": ["emails"],
        },
    )
    registry.register(
        name="google__create_event",
        description=(
            "Create a new Google Calendar event with optional attendees, location, and description. "
            "Only for a new event that does not exist yet: never use it to change, rename or reschedule "
            "an existing event — call google__update_event with the event's ID for that (find the ID with "
            "google__search_events or google__list_events). "
            "Set add_meet_link=True to auto-create a new Google Meet conference. "
            "Or set meet_link to the URI of an existing Meet space." + OVERLAP_RULE
        ),
        handler=_h(google__create_event),
        parameters={
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "Event title"},
                "start": {
                    "type": "string",
                    "description": "Start time ISO 8601 as LOCAL wall-clock time (e.g. 2026-03-28T14:00:00); "
                    "without a UTC offset it is read in the calendar's timezone (or the timezone parameter). "
                    "A bare date (YYYY-MM-DD) makes an all-day event",
                },
                "end": {
                    "type": "string",
                    "description": f"End time ISO 8601, same rules as start. {ALL_DAY_END_RULE}",
                },
                "calendar_id": {"type": "string", "default": "primary"},
                "description": {"type": "string", "default": ""},
                "location": {"type": "string", "default": ""},
                "attendees": {"type": "string", "description": "Comma-separated email addresses", "default": ""},
                "timezone": {
                    "type": "string",
                    "description": "IANA timezone for start/end when they carry no UTC offset "
                    "(default: the calendar's timezone). Leave empty unless the user names another zone",
                    "default": "",
                },
                "add_meet_link": {
                    "type": "boolean",
                    "description": "Auto-create a new Google Meet conference for this event",
                    "default": False,
                },
                "meet_link": {
                    "type": "string",
                    "description": "URI of an existing Meet space (e.g. https://meet.google.com/abc-defg-hij)",
                    "default": "",
                },
                "send_updates": {
                    "type": "string",
                    "description": "Email invitations to attendees: 'all' | 'externalOnly' | 'none' (default)",
                    "default": "",
                },
                "idempotency_key": {
                    "type": "string",
                    "description": "Optional dedup key for EXACT re-calls: the same key with the same calendar, "
                    "title, start and end returns the existing event instead of a duplicate (safe retries). "
                    "It does not match an event whose details differ — a changed time creates a new event",
                    "default": "",
                },
                "allow_overlap": {"type": "boolean", "description": ALLOW_OVERLAP_DESCRIPTION, "default": False},
            },
            "required": ["summary", "start", "end"],
        },
        require_approval=True,
    )
    registry.register(
        name="google__update_event",
        description=(
            "Edit an existing calendar event (meeting or appointment) by its ID: reschedule or move it to "
            "another time or day, rename it, change the time, or change details such as description or "
            "location. Empty fields are kept, but a new start alone moves the end too (duration kept); the "
            "event keeps its ID. Use this — not google__create_event — for any change to an event; without "
            "the ID, find it first with google__search_events (and calendar_id, if not primary). "
            "Times without a UTC offset are read in the calendar's timezone, as listed; the event keeps "
            "its own timezone." + ASK_FOR_TIME_RULE + OVERLAP_RULE
        ),
        handler=_h(google__update_event),
        parameters={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "calendar_id": {
                    "type": "string",
                    "description": "The calendar the event was listed or found on (default: primary)",
                    "default": "primary",
                },
                "summary": {"type": "string", "default": ""},
                "start": {
                    "type": "string",
                    "description": "New start, ISO 8601 local wall-clock time (e.g. 2026-03-28T17:00:00), or a date "
                    "for an all-day event. Given without end, the end moves with it (duration kept)",
                    "default": "",
                },
                "end": {
                    "type": "string",
                    "description": f"New end, same rules as start. Given without start, the start stays. "
                    f"{ALL_DAY_END_RULE}",
                    "default": "",
                },
                "description": {"type": "string", "default": ""},
                "location": {"type": "string", "default": ""},
                "timezone": {
                    "type": "string",
                    "description": "IANA timezone for offset-less start/end (default: the calendar's "
                    "timezone). Leave empty unless the user names another zone",
                    "default": "",
                },
                "allow_overlap": {"type": "boolean", "description": ALLOW_OVERLAP_DESCRIPTION, "default": False},
            },
            "required": ["event_id"],
        },
        require_approval=True,
    )
    registry.register(
        name="google__delete_event",
        description="Delete (cancel) a calendar event.",
        handler=_h(google__delete_event),
        parameters={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "calendar_id": {"type": "string", "default": "primary"},
            },
            "required": ["event_id"],
        },
        require_approval=True,
    )
    registry.register(
        name="google__move_event",
        description=(
            "Move a calendar event to a different calendar. This is not for changing the time: "
            "to reschedule an event, use google__update_event." + OVERLAP_RULE
        ),
        handler=_h(google__move_event),
        parameters={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "destination_calendar_id": {"type": "string"},
                "source_calendar_id": {"type": "string", "default": "primary"},
                "allow_overlap": {"type": "boolean", "description": ALLOW_OVERLAP_DESCRIPTION, "default": False},
            },
            "required": ["event_id", "destination_calendar_id"],
        },
        require_approval=True,
    )
    registry.register(
        name="google__accept_event",
        description="Accept a calendar invitation.",
        handler=_h(google__accept_event),
        parameters={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "calendar_id": {"type": "string", "default": "primary"},
            },
            "required": ["event_id"],
        },
        require_approval=True,
    )
    registry.register(
        name="google__decline_event",
        description="Decline a calendar invitation.",
        handler=_h(google__decline_event),
        parameters={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "calendar_id": {"type": "string", "default": "primary"},
            },
            "required": ["event_id"],
        },
        require_approval=True,
    )
    registry.register(
        name="google__add_google_meet",
        description="Add a Google Meet video conference link to an existing calendar event.",
        handler=_h(google__add_google_meet),
        parameters={
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "calendar_id": {"type": "string", "default": "primary"},
            },
            "required": ["event_id"],
        },
        require_approval=True,
    )
    return 12
