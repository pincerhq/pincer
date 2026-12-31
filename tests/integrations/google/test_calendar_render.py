"""
Pincer reports local, stored times (calendar reliability, slice B).

Driven through the real calendar tools against the stateful fake. The owner's
calendar is reported by Google as ``Europe/Kiev`` (legacy alias) while the
agent clock is ``Europe/Berlin`` (PINCER_TIMEZONE) or ``Europe/Kyiv`` (identity).
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from googleapiclient.errors import HttpError

from integrations.google.fake_calendar import FakeCalendarService
from pincer.integrations.google import tools_calendar
from pincer.integrations.google.calendar_render import EDIT_HINT, CalendarReplyZones
from pincer.integrations.google.calendar_tz import INVALID_DATE_MESSAGE, INVALID_DATE_TIME_MESSAGE, is_date_only
from pincer.integrations.google.calendar_writer import CalendarWriteNotConfirmedError
from pincer.integrations.google.tools_calendar import (
    REVERSED_ALL_DAY_MESSAGE,
    google__check_freebusy,
    google__create_event,
    google__get_event,
    google__list_events,
    google__search_events,
    google__update_event,
)
from pincer.llm.base import ToolCall

KIEV_NOTE = (
    "Note: times are in this calendar's timezone (Europe/Kiev), which differs from your clock timezone (Europe/Berlin)."
)
LINK1 = "https://calendar.google.com/calendar/event?eid=evt1"
PATCH_TOOLS = {"google__accept_event", "google__decline_event", "google__add_google_meet"}
UNCONFIRMED_WRITES = [
    (
        "google__create_event",
        # Over the seeded event on purpose: these tests are about the write itself, not the overlap guard.
        {"summary": "Dentist", "start": "2026-11-12T10:00:00", "end": "2026-11-12T11:00:00", "allow_overlap": True},
    ),
    ("google__update_event", {"event_id": "evt1", "summary": "Dentist (moved)", "start": "2026-11-12T17:00:00"}),
    ("google__accept_event", {"event_id": "evt1"}),
    ("google__decline_event", {"event_id": "evt1"}),
    ("google__add_google_meet", {"event_id": "evt1"}),
    ("google__move_event", {"event_id": "evt1", "destination_calendar_id": "berlin@group.calendar.google.com"}),
]
WRITE_LOG_OPS = {
    "google__create_event": "create",
    "google__update_event": "update",
    "google__accept_event": "accept",
    "google__decline_event": "decline",
    "google__add_google_meet": "add_meet",
    "google__move_event": "move",
}
#: The read tools that take a range, called as ``call(factory, context, time_min=..., time_max=...)``.
READ_TOOLS = [
    lambda factory, ctx, **kw: google__list_events(factory, context=ctx, **kw),
    lambda factory, ctx, **kw: google__search_events(factory, query="Dentist", context=ctx, **kw),
    lambda factory, ctx, **kw: google__check_freebusy(factory, emails="me@example.com", context=ctx, **kw),
]


pytestmark = pytest.mark.usefixtures("berlin_deployment")


@pytest.fixture
def fake():
    return FakeCalendarService({"primary": "Europe/Kiev", "berlin@group.calendar.google.com": "Europe/Berlin"})


def _created(fake: FakeCalendarService) -> tuple[str, str]:
    """ID and link of the event the last insert created (its client-supplied ID)."""
    event_id = fake.sent("events.insert")[-1]["body"]["id"]
    return event_id, f"https://calendar.google.com/calendar/event?eid={event_id}"


def _seed_day(fake: FakeCalendarService) -> None:
    """A New-York-zoned standup (03:00 NY = 10:00 Kyiv) and an all-day holiday on 2026-11-12."""
    fake.seed_event("primary", "Standup", "2026-11-12T03:00:00", "2026-11-12T04:00:00", time_zone="America/New_York")
    fake.seed_all_day("primary", "Holiday", "2026-11-12", "2026-11-13")


# ── Reads ────────────────────────────────────────────────────────────────────


def test_calendar_reply_ignores_notes_in_event_text_and_already_named_zones():
    zones = CalendarReplyZones()
    zones.record("google__list_events", f"1 event(s), times in Europe/Kiev:\n{KIEV_NOTE}")
    reply = "Moved to 17:00 (Europe/Kiev)."
    assert zones.apply(reply) == reply
    zones = CalendarReplyZones()
    zones.record("google__list_events", f"1 event(s), times in Europe/Berlin:\n  Meeting\n{KIEV_NOTE}")
    assert zones.apply("Done.") == "Done."


@pytest.mark.parametrize("tool", ["google__create_event", "google__update_event", "google__move_event"])
async def test_calendar_overlap_names_the_display_zone(fake_registry, fake, tool):
    fake.seed_event("primary", "Standup", "2026-11-12T17:00:00+02:00", "2026-11-12T18:00:00+02:00")
    args = {"summary": "Dentist", "start": "2026-11-12T17:00:00", "end": "2026-11-12T18:00:00"}
    if tool == "google__update_event":
        event = fake.seed_event("primary", "Dentist", "2026-11-12T09:00:00+02:00", "2026-11-12T10:00:00+02:00")
        args = {"event_id": event, "start": args["start"]}
    elif tool == "google__move_event":
        fake.add_calendar("other", "Europe/Kiev")
        event = fake.seed_event("other", "Dentist", "2026-11-12T17:00:00+02:00", "2026-11-12T18:00:00+02:00")
        args = {"event_id": event, "source_calendar_id": "other", "destination_calendar_id": "primary"}
    result = await fake_registry.execute(tool, args, context={"timezone": "Europe/Berlin"})
    assert "Standup" in result and KIEV_NOTE in result
    zones = CalendarReplyZones()
    assert "next to each time" in zones.record(tool, result)
    assert zones.apply("Standup 17:00–18:00. Keep both?").endswith("Timezone: Europe/Kiev")


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "  ",
        "09:00 your time",
        "17:00 your time",
        "17:00 Kyiv time",
        "17:00 Europe/Kyiv",
        "16:00 Europe/Berlin",
        "16:00 CET",
        "16:00 UTC+1",
        "16:00 Ortszeit",
        "Done.",
        "At 16:00",
    ],
)
async def test_calendar_reply_preserves_explicit_or_unmatched_times(fake_factory, fake, reply):
    fake.seed_event("primary", "Standup", "2026-11-12T17:00:00+02:00", "2026-11-12T18:00:00+02:00")
    zones = CalendarReplyZones()
    zones.record("google__list_events", await google__list_events(fake_factory, time_min="2026-11-12"))
    assert zones.apply(reply) == reply


async def test_list_shows_local_times_zone_header_all_day_ids_and_note(fake_factory, fake):
    _seed_day(fake)

    result = await google__list_events(fake_factory, time_min="2026-11-12", time_max="2026-11-12")

    assert result == (
        "2 event(s) (2026-11-12), times in Europe/Kiev:\n"
        f"{KIEV_NOTE}\n"
        "  2026-11-12 → 2026-11-12 — Holiday | all day\n"
        "  ID: evt2\n"
        "  2026-11-12T10:00:00+02:00 → 2026-11-12T11:00:00+02:00 — Standup | event zone America/New_York\n"
        "  ID: evt1\n"
        f"{EDIT_HINT}"
    )


async def test_search_shows_local_times_and_zone_header(fake_factory, fake):
    _seed_day(fake)

    result = await google__search_events(fake_factory, query="Standup")

    assert result.splitlines()[0] == "Found 1 event(s), times in Europe/Kiev:"
    assert (
        "  2026-11-12T10:00:00+02:00 → 2026-11-12T11:00:00+02:00 — Standup | event zone America/New_York"
        in result.splitlines()
    )


async def test_get_shows_local_time_and_zone(fake_factory, fake):
    _seed_day(fake)

    result = await google__get_event(fake_factory, event_id="evt1")

    lines = result.splitlines()
    assert "Start:       2026-11-12T10:00:00+02:00" in lines
    assert "End:         2026-11-12T11:00:00+02:00" in lines
    assert "Times shown in: Europe/Kiev" in lines
    assert KIEV_NOTE in lines


async def test_get_all_day_event_says_all_day(fake_factory, fake):
    _seed_day(fake)

    result = await google__get_event(fake_factory, event_id="evt2")

    assert "Start:       2026-11-12 (all day)" in result.splitlines()
    assert "End:         2026-11-12 (all day)" in result.splitlines()


async def test_multi_day_all_day_event_shows_its_last_day_not_googles_exclusive_end(fake_factory, fake):
    fake.seed_all_day("primary", "Trip", "2026-11-12", "2026-11-15")

    result = await google__list_events(fake_factory, time_min="2026-11-12", time_max="2026-11-14")

    assert "  2026-11-12 → 2026-11-14 — Trip | all day" in result.splitlines()


async def test_every_listed_event_carries_its_id_line(fake_factory, fake):
    _seed_day(fake)
    fake.seed_event("primary", "Lunch", "2026-11-12T13:00:00+02:00", "2026-11-12T14:00:00+02:00")

    result = await google__list_events(fake_factory, time_min="2026-11-12", time_max="2026-11-12")

    ids = [line.strip() for line in result.splitlines() if line.startswith("  ID: ")]
    assert ids == ["ID: evt2", "ID: evt1", "ID: evt3"]


# ── Mismatch note ────────────────────────────────────────────────────────────


async def test_kiev_calendar_under_kyiv_identity_clock_shows_no_note(fake_registry, fake):
    """Europe/Kiev (Google's legacy alias) and Europe/Kyiv are one zone."""
    _seed_day(fake)

    result = await fake_registry.execute(
        "google__list_events",
        {"time_min": "2026-11-12", "time_max": "2026-11-12"},
        context={"timezone": "Europe/Kyiv"},
    )

    assert result.splitlines()[0] == "2 event(s) (2026-11-12), times in Europe/Kiev:"
    assert "Note:" not in result


async def test_matching_zones_show_no_note(fake_factory, fake):
    fake.seed_event("berlin@group.calendar.google.com", "Gym", "2026-11-12T18:00:00+01:00", "2026-11-12T19:00:00+01:00")

    result = await google__list_events(
        fake_factory, calendar_id="berlin@group.calendar.google.com", time_min="2026-11-12", time_max="2026-11-12"
    )

    assert result.splitlines()[0] == "1 event(s) (2026-11-12), times in Europe/Berlin:"
    assert "Note:" not in result


# ── Writes ───────────────────────────────────────────────────────────────────


async def test_create_confirmation_quotes_stored_times_zone_id_and_link(fake_factory, fake):
    result = await google__create_event(
        fake_factory, summary="Dentist", start="2026-11-12T10:00:00", end="2026-11-12T11:00:00"
    )

    event_id, link = _created(fake)
    assert result == (
        "Event created: 'Dentist'\n"
        "Start: 2026-11-12T10:00:00+02:00 | End: 2026-11-12T11:00:00+02:00 (Europe/Kiev)\n"
        f"{KIEV_NOTE}\n"
        f"ID: {event_id}\n"
        f"Link: {link}"
    )


async def test_create_reports_what_google_stored_not_what_was_requested(fake_factory, fake):
    def _google_shifts_it(event):
        for key in ("start", "end"):
            moved = (
                FakeCalendarService.instants(event, "Europe/Kiev")[0 if key == "start" else 1] + timedelta(minutes=30)
            ).isoformat()
            event[key]["dateTime"] = moved

    fake.on_store = _google_shifts_it

    result = await google__create_event(
        fake_factory, summary="Dentist", start="2026-11-12T10:00:00", end="2026-11-12T11:00:00"
    )

    assert "Start: 2026-11-12T10:30:00+02:00 | End: 2026-11-12T11:30:00+02:00 (Europe/Kiev)" in result.splitlines()


async def test_update_confirmation_quotes_stored_times_zone_id_and_link(fake_factory, fake):
    await google__create_event(fake_factory, summary="Dentist", start="2026-11-12T10:00:00", end="2026-11-12T11:00:00")
    event_id, link = _created(fake)

    result = await google__update_event(
        fake_factory, event_id=event_id, start="2026-11-12T17:00:00", end="2026-11-12T18:00:00"
    )

    assert result == (
        "Event updated: 'Dentist'\n"
        "Start: 2026-11-12T17:00:00+02:00 | End: 2026-11-12T18:00:00+02:00 (Europe/Kiev)\n"
        f"{KIEV_NOTE}\n"
        f"ID: {event_id}\n"
        f"Link: {link}"
    )


async def test_create_then_get_by_returned_id_returns_the_same_event(fake_factory, fake):
    created = await google__create_event(
        fake_factory, summary="Dentist", start="2026-11-12T10:00:00", end="2026-11-12T11:00:00"
    )
    event_id = re.search(r"^ID: (\S+)$", created, re.MULTILINE).group(1)
    created_start = re.search(r"^Start: (\S+) \|", created, re.MULTILINE).group(1)

    fetched = await google__get_event(fake_factory, event_id=event_id)

    assert "Title:       Dentist" in fetched.splitlines()
    assert f"Start:       {created_start}" in fetched.splitlines()
    assert f"ID:          {event_id}" in fetched.splitlines()


@pytest.mark.parametrize(
    ("tool", "arguments"),
    UNCONFIRMED_WRITES,
)
async def test_write_response_without_id_is_an_unconfirmed_error(
    fake_registry, fake, settings, mock_llm, session_manager, cost_tracker, tool, arguments
):
    from pincer.core.agent import Agent

    fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")
    fake.drop_id_on_write = True
    agent = Agent(settings, mock_llm, session_manager, cost_tracker, fake_registry)

    result = await agent._execute_tool(ToolCall(id="tc1", name=tool, arguments=dict(arguments)), "u1", "test")

    assert result.is_error is True
    assert "not confirmed" in result.content
    assert "may or may not exist" in result.content
    assert "created" not in result.content.lower()
    assert "updated" not in result.content.lower()
    assert not result.content.startswith(("Accepted", "Declined", "Google Meet added", "Event evt1 moved"))
    if tool in PATCH_TOOLS:  # precondition: the write really reached Google
        assert [name for name, _kw in fake.calls if name == "events.patch"] == ["events.patch"]
    if tool == "google__move_event":  # precondition: the move really committed
        assert [e["id"] for e in fake.events_on("berlin@group.calendar.google.com")] == ["evt1"]


@pytest.mark.parametrize(("tool", "arguments"), UNCONFIRMED_WRITES)
async def test_an_unconfirmed_write_is_still_in_the_write_log(fake_registry, fake, caplog, tool, arguments):
    fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")
    fake.drop_id_on_write = True

    with (
        caplog.at_level(logging.INFO, logger="pincer.integrations.google.calendar_writer"),
        pytest.raises(CalendarWriteNotConfirmedError),
    ):
        await fake_registry.execute(tool, dict(arguments), context={"turn_id": "turn-x"})

    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("calendar_write ")]
    assert len(lines) == 1, lines
    assert lines[0].startswith(f"calendar_write op={WRITE_LOG_OPS[tool]} turn=turn-x ")
    assert " event=- " not in lines[0]
    assert lines[0].endswith(" confirmed=False")  # an attempt, told apart from a confirmed write


@pytest.mark.parametrize(("tool", "arguments"), UNCONFIRMED_WRITES)
async def test_a_confirmed_write_says_so_in_the_write_log(fake_registry, fake, caplog, tool, arguments):
    fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")

    with caplog.at_level(logging.INFO, logger="pincer.integrations.google.calendar_writer"):
        await fake_registry.execute(tool, dict(arguments), context={"turn_id": "turn-x"})

    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("calendar_write ")]
    assert [line.rsplit(" ", 1)[-1] for line in lines] == ["confirmed=True"], lines


RAISED_WRITES = [
    *UNCONFIRMED_WRITES,
    ("google__delete_event", {"event_id": "evt1"}),
]
WRITE_LOG_OPS_WITH_DELETE = {**WRITE_LOG_OPS, "google__delete_event": "delete"}


def _write_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("calendar_write ")]


async def test_an_unconfirmed_write_logs_the_requested_times(fake_registry, fake, caplog):
    """Review 3: the confirmed=False line logged Google's empty response (start=- end=- tz=-)."""
    fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")
    fake.drop_id_on_write = True

    def _response_without_times(event):
        event.pop("start", None)
        event.pop("end", None)

    fake.on_store = _response_without_times
    arguments = {"event_id": "evt1", "start": "2026-11-12T17:00:00"}
    with (
        caplog.at_level(logging.INFO, logger="pincer.integrations.google.calendar_writer"),
        pytest.raises(CalendarWriteNotConfirmedError),
    ):
        await fake_registry.execute("google__update_event", arguments, context={"turn_id": "turn-x"})

    assert _write_lines(caplog) == [
        "calendar_write op=update turn=turn-x call=- calendar=primary event=evt1 "
        "start=2026-11-12T17:00:00+02:00 end=2026-11-12T18:00:00+02:00 tz=Europe/Kiev dedup=False confirmed=False"
    ]


@pytest.mark.parametrize(("tool", "arguments"), RAISED_WRITES)
async def test_a_write_that_raises_still_logs_one_attempt_line(
    fake_registry, fake, caplog, monkeypatch, tool, arguments
):
    """Review 3: a non-retriable HttpError (or retries exhausted, or move's unrecovered error) logged no
    calendar_write line at all."""
    from integrations.google.fake_calendar import http_error
    from pincer.integrations.google import calendar_writer

    fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")

    async def _refused(_fn, *_args, **_kwargs):
        raise http_error(400, "Bad Request")

    monkeypatch.setattr(calendar_writer, "with_backoff", _refused)
    with caplog.at_level(logging.INFO, logger="pincer.integrations.google.calendar_writer"), pytest.raises(HttpError):
        await fake_registry.execute(tool, dict(arguments), context={"turn_id": "turn-x"})

    lines = _write_lines(caplog)
    assert len(lines) == 1, lines
    assert lines[0].startswith(f"calendar_write op={WRITE_LOG_OPS_WITH_DELETE[tool]} turn=turn-x ")
    assert lines[0].endswith(" confirmed=False error=HttpError 400")


@pytest.mark.parametrize(("tool", "arguments"), RAISED_WRITES)
async def test_a_write_cancelled_by_a_timeout_still_logs_one_attempt_line(
    fake_registry, fake, caplog, monkeypatch, tool, arguments
):
    """Review 4: the in-call gate's wait_for cancels a slow write with CancelledError (a BaseException),
    which logged no calendar_write line while the thread's execute() could still commit."""
    from pincer.integrations.google import calendar_writer

    fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")

    async def _slow(_fn, *_args, **_kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(calendar_writer, "with_backoff", _slow)
    with (
        caplog.at_level(logging.INFO, logger="pincer.integrations.google.calendar_writer"),
        pytest.raises(TimeoutError),
    ):
        await asyncio.wait_for(
            fake_registry.execute(tool, dict(arguments), context={"turn_id": "turn-x"}), timeout=0.05
        )

    lines = _write_lines(caplog)
    assert len(lines) == 1, lines
    assert lines[0].startswith(f"calendar_write op={WRITE_LOG_OPS_WITH_DELETE[tool]} turn=turn-x ")
    assert lines[0].endswith(" confirmed=False error=CancelledError")


@pytest.mark.usefixtures("instant_backoff")
async def test_a_create_whose_retries_run_out_logs_the_requested_times_and_the_error(fake_registry, fake, caplog):
    for _ in range(6):  # the first attempt and all 5 retries
        fake.fail_next("events.insert", "before-commit")
    arguments = {"summary": "Dentist", "start": "2026-11-12T10:00:00", "end": "2026-11-12T11:00:00"}

    with caplog.at_level(logging.INFO, logger="pincer.integrations.google.calendar_writer"), pytest.raises(HttpError):
        await fake_registry.execute("google__create_event", arguments, context={"turn_id": "turn-x"})

    [line] = _write_lines(caplog)
    assert line.startswith("calendar_write op=create turn=turn-x call=- calendar=primary event=")
    assert line.endswith(
        " start=2026-11-12T10:00:00+02:00 end=2026-11-12T11:00:00+02:00 tz=Europe/Kiev"
        " dedup=False confirmed=False error=HttpError 503"
    )
    assert " event=- " not in line
    assert fake.events_on("primary") == []


# ── Voice format contract on real renderer output ────────────────────────────


async def test_voice_link_extraction_reads_real_create_output(fake_registry, fake):
    result = await fake_registry.execute(
        "google__create_event",
        {
            "summary": "Zahnreinigung",
            "start": "2026-08-25T14:00:00+02:00",
            "end": "2026-08-25T14:30:00+02:00",
            "timezone": "Europe/Berlin",
        },
    )

    # The exact patterns voice/scheduling.py and voice/receptionist/session.py use.
    _event_id, link = _created(fake)
    assert re.search(r"Link: (\S+)", result).group(1) == link
    assert re.search(r"Link:\s*(\S+)", result).group(1) == link


async def test_voice_tool_speech_reads_real_list_output(fake_registry, fake):
    from pincer.voice import tool_speech

    fake.seed_event("primary", "Beratung", "2026-11-12T14:00:00+02:00", "2026-11-12T15:00:00+02:00")
    fake.seed_event("primary", "Termin", "2026-11-12T16:00:00+02:00", "2026-11-12T17:00:00+02:00")
    result = await fake_registry.execute("google__list_events", {"time_min": "2026-11-12", "time_max": "2026-11-12"})

    spoken = tool_speech.render("google__list_events", result, "en")

    assert spoken.startswith("There are 2 appointment(s): ")
    assert "Beratung" in spoken
    assert "Termin" in spoken


# ── Live-measured Google behaviour and review fixes ──────────────────────────


async def test_fake_stores_datetime_in_the_calendar_offset_keeping_the_events_zone(fake_factory, fake):
    """Measured on the owner's real calendar (2026-11-01): an event created on the Europe/Kiev
    calendar with timeZone America/New_York at 10:00 came back from events().get as
    start={'dateTime': '2026-11-21T17:00:00+02:00', 'timeZone': 'America/New_York'} — the
    calendar's offset, the event's zone. The fake must do the same."""
    await google__create_event(
        fake_factory,
        summary="NY call",
        start="2026-11-21T10:00:00",
        end="2026-11-21T11:00:00",
        timezone="America/New_York",
    )

    assert fake.event("primary", _created(fake)[0])["start"] == {
        "dateTime": "2026-11-21T17:00:00+02:00",
        "timeZone": "America/New_York",
    }


async def test_caller_zone_confirmation_names_the_events_zone_not_the_calendars(fake_registry, fake):
    result = await fake_registry.execute(
        "google__create_event",
        {
            "summary": "NY call",
            "start": "2026-11-21T10:00:00",
            "end": "2026-11-21T11:00:00",
            "timezone": "America/New_York",
        },
        context={"timezone": "Europe/Kyiv"},
    )

    assert result == (
        "Event created: 'NY call'\n"
        "Start: 2026-11-21T10:00:00-05:00 | End: 2026-11-21T11:00:00-05:00 (America/New_York)\n"
        "Note: times are in the event's timezone (America/New_York), which differs from "
        "your clock timezone (Europe/Kyiv).\n"
        f"ID: {_created(fake)[0]}\n"
        f"Link: {_created(fake)[1]}"
    )


async def test_voice_style_booking_note_names_the_events_zone_without_a_calendar_lookup(fake_registry, fake):
    result = await fake_registry.execute(
        "google__create_event",
        {
            "summary": "Zahnreinigung",
            "start": "2026-08-25T14:00:00+02:00",
            "end": "2026-08-25T14:30:00+02:00",
            "timezone": "Europe/Berlin",
        },
        context={"timezone": "Europe/Kyiv"},
    )

    assert (
        "Note: times are in the event's timezone (Europe/Berlin), which differs from your clock timezone (Europe/Kyiv)."
    ) in result.splitlines()
    assert "this calendar's timezone" not in result
    assert fake.sent("calendars.get") == []


async def test_list_header_shows_the_inclusive_last_local_day(fake_factory, fake):
    fake.seed_event("primary", "Lunch", "2026-11-13T13:00:00+02:00", "2026-11-13T14:00:00+02:00")

    two_days = await google__list_events(fake_factory, time_min="2026-11-12", time_max="2026-11-13")
    midday_end = await google__list_events(fake_factory, time_min="2026-11-12", time_max="2026-11-13T15:00:00")
    empty_day = await google__list_events(fake_factory, time_min="2026-11-20", time_max="2026-11-20")

    assert two_days.splitlines()[0] == "1 event(s) (2026-11-12 – 2026-11-13), times in Europe/Kiev:"
    assert midday_end.splitlines()[0] == "1 event(s) (2026-11-12 – 2026-11-13), times in Europe/Kiev:"
    assert empty_day == "No events on 2026-11-20."


async def test_get_shows_the_events_own_zone_when_it_differs_from_the_calendars(fake_factory, fake):
    _seed_day(fake)  # evt1 is America/New_York on the Europe/Kiev calendar
    same = fake.seed_event("primary", "Local", "2026-11-12T12:00:00", "2026-11-12T13:00:00", time_zone="Europe/Kyiv")

    differs = await google__get_event(fake_factory, event_id="evt1")
    equivalent = await google__get_event(fake_factory, event_id=same)

    assert "Times shown in: Europe/Kiev" in differs.splitlines()
    assert "Event's own timezone: America/New_York" in differs.splitlines()
    assert "own timezone" not in equivalent


async def test_offset_less_move_of_a_legacy_event_is_confirmed_in_the_listed_zone(fake_factory, fake):
    """PR #316 live check: a Berlin-zoned event on the Kiev calendar is listed in Kiev time; "move it to
    15:00" is stored as 15:00 Kiev (T1) and must be CONFIRMED as 15:00 there, not as 14:00 Berlin — the
    model relays the confirmation. The event's own zone (kept) is named, as get names it."""
    fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00", "2026-11-12T11:00:00", time_zone="Europe/Berlin")
    listed = await google__list_events(fake_factory, time_min="2026-11-12", time_max="2026-11-12")
    assert "  2026-11-12T11:00:00+02:00 → 2026-11-12T12:00:00+02:00 — Dentist | event zone Europe/Berlin" in (
        listed.splitlines()
    ), listed  # precondition: the listed zone is Kiev

    result = await google__update_event(fake_factory, event_id="evt1", start="2026-11-12T15:00:00")

    assert fake.event("primary", "evt1")["start"]["timeZone"] == "Europe/Berlin"  # what is stored is unchanged
    assert result.splitlines()[1:3] == [
        "Start: 2026-11-12T15:00:00+02:00 | End: 2026-11-12T16:00:00+02:00 (Europe/Kiev)",
        "Event's own timezone: Europe/Berlin",
    ]


# ── Confirmation zone comes from the stored copy (B review R1) ───────────────


async def test_update_confirmation_zone_is_the_stored_one_not_the_requested_one(fake_factory, fake):
    """update(summary only, timezone="America/New_York") leaves Google storing Europe/Kiev."""
    fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00", "2026-11-12T11:00:00", time_zone="Europe/Kiev")

    result = await google__update_event(fake_factory, event_id="evt1", summary="Renamed", timezone="America/New_York")

    assert fake.event("primary", "evt1")["start"]["timeZone"] == "Europe/Kiev"
    assert result == (
        "Event updated: 'Renamed'\n"
        "Start: 2026-11-12T10:00:00+02:00 | End: 2026-11-12T11:00:00+02:00 (Europe/Kiev)\n"
        f"{KIEV_NOTE}\n"
        "ID: evt1\n"
        f"Link: {LINK1}"
    )


async def test_idempotent_hit_shows_the_existing_events_stored_zone(fake_factory, fake):
    await google__create_event(
        fake_factory, summary="Dentist", start="2026-11-12T10:00:00", end="2026-11-12T11:00:00", idempotency_key="k1"
    )

    # The same instant, asked for in New York time: same key + same details = the same event.
    again = await google__create_event(
        fake_factory,
        summary="Dentist",
        start="2026-11-12T03:00:00",
        end="2026-11-12T04:00:00",
        timezone="America/New_York",
        idempotency_key="k1",
    )

    assert len(fake.events_on("primary")) == 1
    assert again.splitlines()[:2] == [
        "Event already created: 'Dentist' (it already exists — not duplicated)",
        "Start: 2026-11-12T10:00:00+02:00 | End: 2026-11-12T11:00:00+02:00 (Europe/Kiev)",
    ]
    assert "event's timezone" not in again


# ── All-day only, missing stored times (B review R3, R4) ─────────────────────


async def test_all_day_only_results_show_no_mismatch_note(fake_factory, fake):
    fake.seed_all_day("primary", "Holiday", "2026-11-12", "2026-11-13")

    listed = await google__list_events(fake_factory, time_min="2026-11-12", time_max="2026-11-12")
    got = await google__get_event(fake_factory, event_id="evt1")

    assert listed.splitlines()[0] == "1 event(s) (2026-11-12), times in Europe/Kiev:"
    assert "Note:" not in listed
    assert "Note:" not in got


async def test_write_response_with_id_but_no_times_says_stored_times_unavailable(fake_factory, fake):
    def _response_without_times(event):
        event.pop("start", None)
        event.pop("end", None)

    fake.on_store = _response_without_times

    result = await google__create_event(
        fake_factory, summary="Dentist", start="2026-11-12T10:00:00", end="2026-11-12T11:00:00"
    )

    event_id, link = _created(fake)
    assert result == (f"Event created: 'Dentist'\nStart: (stored times unavailable)\nID: {event_id}\nLink: {link}")


# ── Creating an all-day event (PR #316 review) ──────────────────────────────


@pytest.mark.parametrize(
    ("end", "stored_end", "shown_end"),
    [
        ("2026-11-14", "2026-11-14", "2026-11-13"),  # Google's exclusive end, as given: the 12th and 13th
        ("2026-11-12", "2026-11-13", "2026-11-12"),  # the same day as the start: that one day
    ],
)
async def test_create_with_bare_dates_makes_an_all_day_event(fake_factory, fake, end, stored_end, shown_end):
    result = await google__create_event(fake_factory, summary="Holiday", start="2026-11-12", end=end)

    event_id, _link = _created(fake)
    stored = fake.event("primary", event_id)
    assert (stored["start"], stored["end"]) == ({"date": "2026-11-12"}, {"date": stored_end})
    assert result.splitlines()[:2] == [
        "Event created: 'Holiday'",
        f"Start: 2026-11-12 (all day) | End: {shown_end} (all day) (Europe/Kiev)",
    ]


@pytest.mark.parametrize(
    ("start", "end"), [("2026-11-12", "2026-11-12T12:00:00"), ("2026-11-12T10:00:00", "2026-11-13")]
)
async def test_create_with_one_bare_date_is_refused_before_writing(fake_factory, fake, start, end):
    with pytest.raises(ValueError, match="both start and end as dates"):
        await google__create_event(fake_factory, summary="Holiday", start=start, end=end)

    assert fake.sent("events.insert") == []


async def test_an_all_day_end_before_the_start_is_refused_before_writing(fake_factory, fake):
    """PR #316 review: a reversed range is a model mistake, not "that one day"."""
    with pytest.raises(ValueError) as refused:
        await google__create_event(fake_factory, summary="Vacation", start="2026-11-10", end="2026-11-03")

    assert str(refused.value) == REVERSED_ALL_DAY_MESSAGE
    assert fake.sent("events.insert") == []


def test_the_create_schema_says_bare_dates_are_all_day_and_the_end_is_exclusive(fake_registry):
    """PR #316 review: "vacation Nov 3 to Nov 5" must reach Google as end 2026-11-06."""
    [create] = [tool for tool in fake_registry.get_schemas() if tool["name"] == "google__create_event"]
    start, end = (create["input_schema"]["properties"][key]["description"] for key in ("start", "end"))

    assert "A bare date (YYYY-MM-DD) makes an all-day event" in start
    assert "the end date is EXCLUSIVE: pass the day after the last day" in end
    assert "Nov 3 to Nov 5 -> end 2026-11-06" in end


# ── Updating to an all-day range follows create's rules (PR #316 review 3) ────


async def test_an_all_day_update_with_end_equal_to_start_means_that_one_day(fake_factory, fake):
    """Review 3: start == end was sent as is, and Google refused it as an empty range."""
    event_id = fake.seed_all_day("primary", "Vacation", "2026-11-03", "2026-11-06")

    result = await google__update_event(fake_factory, event_id=event_id, start="2026-11-05", end="2026-11-05")

    stored = fake.event("primary", event_id)
    assert (stored["start"], stored["end"]) == ({"date": "2026-11-05"}, {"date": "2026-11-06"})
    assert result.splitlines()[1] == "Start: 2026-11-05 (all day) | End: 2026-11-05 (all day) (Europe/Kiev)"


async def test_an_all_day_update_with_end_before_start_is_refused_before_writing(fake_factory, fake):
    event_id = fake.seed_all_day("primary", "Vacation", "2026-11-03", "2026-11-06")

    with pytest.raises(ValueError) as refused:
        await google__update_event(fake_factory, event_id=event_id, start="2026-11-10", end="2026-11-03")

    assert str(refused.value) == REVERSED_ALL_DAY_MESSAGE
    assert fake.sent("events.update") == []


async def test_a_lone_all_day_end_equal_to_the_stored_start_means_that_one_day(fake_factory, fake):
    """Review 4: a bare end alone skipped _all_day_span, so "make it end on Nov 3" on a Nov 3 event
    was sent as an empty range (Google's raw 400)."""
    event_id = fake.seed_all_day("primary", "Vacation", "2026-11-03", "2026-11-04")

    result = await google__update_event(fake_factory, event_id=event_id, end="2026-11-03")

    stored = fake.event("primary", event_id)
    assert (stored["start"], stored["end"]) == ({"date": "2026-11-03"}, {"date": "2026-11-04"})
    assert result.splitlines()[1] == "Start: 2026-11-03 (all day) | End: 2026-11-03 (all day) (Europe/Kiev)"


async def test_a_lone_all_day_end_before_the_stored_start_is_refused_before_writing(fake_factory, fake):
    """Review 4: a raw 400 from Google instead of the reversed-range message."""
    event_id = fake.seed_all_day("primary", "Vacation", "2026-11-03", "2026-11-04")

    with pytest.raises(ValueError) as refused:
        await google__update_event(fake_factory, event_id=event_id, end="2026-11-01")

    assert str(refused.value) == REVERSED_ALL_DAY_MESSAGE
    assert fake.sent("events.update") == []


@pytest.mark.parametrize(
    ("bad", "arguments"),
    [
        ("2026-02-30", {"start": "2026-02-30", "end": "2026-03-02"}),
        ("2026-02-29", {"start": "2026-02-27", "end": "2026-02-29"}),
    ],
)
async def test_create_with_an_impossible_bare_date_names_it(fake_factory, fake, bad, arguments):
    """Review 4: a date that passes the YYYY-MM-DD pattern but does not exist surfaced as
    Python's "day is out of range for month"."""
    with pytest.raises(ValueError) as refused:
        await google__create_event(fake_factory, summary="Vacation", **arguments)

    assert str(refused.value) == INVALID_DATE_MESSAGE.format(value=bad)
    assert fake.sent("events.insert") == []


@pytest.mark.parametrize(
    "arguments",
    [
        {"start": "2026-02-30", "end": "2026-03-02"},  # both bare (_all_day_span)
        {"end": "2026-02-30"},  # a lone end against the stored start (_all_day_span)
        {"start": "2026-02-30"},  # a lone start keeping the stored length (_end_keeping_duration)
    ],
)
async def test_update_with_an_impossible_bare_date_names_it(fake_factory, fake, arguments):
    event_id = fake.seed_all_day("primary", "Vacation", "2026-02-20", "2026-02-21")

    with pytest.raises(ValueError) as refused:
        await google__update_event(fake_factory, event_id=event_id, **arguments)

    assert str(refused.value) == INVALID_DATE_MESSAGE.format(value="2026-02-30")
    assert fake.sent("events.update") == []


def _refusal(value: str) -> str:
    """The message an impossible ``value`` is refused with: a bare date's, or a date-time's."""
    return (INVALID_DATE_MESSAGE if is_date_only(value) else INVALID_DATE_TIME_MESSAGE).format(value=value)


def _on_call_context() -> dict[str, str]:
    from pincer.core.clock import CALL_TIMEZONE_KEY

    return {"timezone": "Europe/Kyiv", CALL_TIMEZONE_KEY: "Europe/Berlin"}


@pytest.mark.parametrize(
    "arguments",
    [
        {"end": "2026-02-30"},  # was KIND_CHANGE_MESSAGE, then the date refusal a turn later
        {"start": "2026-02-30"},
        {"start": "2026-02-30", "end": "2026-03-02"},
        {"start": "2026-02-30T10:00:00"},  # an impossible date-time: was a raw 400
        {"end": "2026-02-28T25:00:00"},  # a real day with an impossible hour
        {"start": "2026-12-05T10:00:00z"},  # lowercase z: was "Could not read the new start"
    ],
)
async def test_update_of_a_timed_event_with_an_impossible_date_names_it(fake_factory, fake, arguments):
    """Issue #337: an impossible date or time on a timed event gets the date refusal first,
    naming the whole value, before the event is read."""
    event_id = fake.seed_event("primary", "Dentist", "2026-02-20T10:00:00+02:00", "2026-02-20T11:00:00+02:00")
    bad = arguments.get("start", arguments.get("end"))

    with pytest.raises(ValueError) as refused:
        await google__update_event(fake_factory, event_id=event_id, **arguments)

    assert str(refused.value) == _refusal(bad)
    assert fake.calls == []


@pytest.mark.parametrize(
    ("start", "end", "bad"),
    [
        ("2026-02-30T10:00:00", "2026-02-30T11:00:00", "2026-02-30T10:00:00"),
        ("2026-02-28T10:00:00", "2026-02-28T10:61:00", "2026-02-28T10:61:00"),
        ("2026-12-05T10:00:00z", "2026-12-05T11:00:00Z", "2026-12-05T10:00:00z"),
    ],
)
async def test_create_with_an_impossible_date_time_names_it(fake_factory, fake, start, end, bad):
    """Issue #337: an impossible date-time reached Google unchanged and came back as a raw 400."""
    with pytest.raises(ValueError) as refused:
        await google__create_event(fake_factory, summary="Dentist", start=start, end=end)

    assert str(refused.value) == _refusal(bad)
    assert fake.calls == []


@pytest.mark.parametrize("call", READ_TOOLS, ids=["list", "search", "freebusy"])
@pytest.mark.parametrize(
    ("bounds", "bad"),
    [
        ({"time_min": "2026-02-30"}, "2026-02-30"),
        ({"time_min": "2026-02-01", "time_max": "2026-02-30"}, "2026-02-30"),
        ({"time_min": "2026-02-30T10:00:00"}, "2026-02-30T10:00:00"),
        ({"time_min": "2026-02-28T25:00"}, "2026-02-28T25:00"),
        (
            {"time_min": "2026-02-01T00:00:00+02:00", "time_max": "2026-02-30T00:00:00+02:00"},
            "2026-02-30T00:00:00+02:00",
        ),
        # PR #428 review: lowercase z passed the check, then _days_after could not read it and
        # the list's default end became now + 7 days, before the start: an empty list.
        ({"time_min": "2026-12-05T10:00:00z"}, "2026-12-05T10:00:00z"),
    ],
)
@pytest.mark.parametrize("on_call", [False, True], ids=["chat", "call"])
async def test_read_ranges_with_an_impossible_date_name_it(fake_factory, fake, call, bounds, bad, on_call):
    """Issue #337: list/search/free-busy bounds showed Python's "day is out of range for month"
    (bare dates) or reached Google unchanged (date-times, and every free/busy bound without a zone).
    The refusal comes before any Google call, the calendar-zone lookup included."""
    with pytest.raises(ValueError) as refused:
        await call(fake_factory, _on_call_context() if on_call else None, **bounds)

    assert str(refused.value) == _refusal(bad)
    assert fake.calls == []


@pytest.mark.parametrize("call", READ_TOOLS, ids=["list", "search", "freebusy"])
async def test_read_ranges_leave_other_date_text_to_google_as_before(fake_factory, fake, call):
    """PR #428 review: only YYYY-MM-DD and YYYY-MM-DD plus a time are checked; a date followed
    by other text still goes to Google unchanged (which refuses it), as before #337."""
    with pytest.raises(HttpError):
        await call(fake_factory, None, time_min="2026-02-01", time_max="2026-02-28 morning")

    sent = fake.calls[-1][1]
    assert "2026-02-28 morning" in (sent.get("timeMax"), sent.get("body", {}).get("timeMax"))


# The tools check their dates first (require_real_dates), so these backstops are unreachable
# through them; PR #428 review: pin them directly, so dropping one fails the suite.


@pytest.mark.parametrize(
    ("time_min", "time_max", "bad"),
    [("2026-02-30", "", "2026-02-30"), ("2026-02-01", "2026-02-28T25:00", "2026-02-28T25:00")],
)
@pytest.mark.parametrize("zone", [ZoneInfo("Europe/Kyiv"), None], ids=["zone", "no-zone"])
def test_range_refuses_an_impossible_bound_itself(time_min, time_max, bad, zone):
    with pytest.raises(ValueError) as refused:
        tools_calendar._range(time_min, time_max, zone, defaults=True)

    assert str(refused.value) == _refusal(bad)


def test_end_keeping_duration_refuses_an_impossible_new_all_day_start_itself():
    with pytest.raises(ValueError) as refused:
        tools_calendar._end_keeping_duration({"date": "2026-02-20"}, {"date": "2026-02-21"}, {"date": "2026-02-30"})

    assert str(refused.value) == _refusal("2026-02-30")


async def test_update_refuses_an_impossible_bare_date_where_it_becomes_a_date_field(fake_factory, fake, monkeypatch):
    """The update loop parses each bare value it stores, even if the up-front check is skipped:
    a lone bare end on a timed event (no all-day span, no kept duration) would otherwise get
    KIND_CHANGE_MESSAGE first, issue #337 item 1."""
    monkeypatch.setattr(tools_calendar, "require_real_dates", lambda *values: None)
    event_id = fake.seed_event("primary", "Dentist", "2026-02-20T10:00:00+02:00", "2026-02-20T11:00:00+02:00")

    with pytest.raises(ValueError) as refused:
        await google__update_event(fake_factory, event_id=event_id, end="2026-02-30")

    assert str(refused.value) == _refusal("2026-02-30")
    assert fake.sent("events.update") == []


def test_the_update_schema_states_the_same_all_day_end_rule_as_create(fake_registry):
    """Review 3: "change my vacation to Nov 3-5" must reach Google as end 2026-11-06 on update too."""
    schemas = {tool["name"]: tool["input_schema"]["properties"] for tool in fake_registry.get_schemas()}
    create_end = schemas["google__create_event"]["end"]["description"]
    update_end = schemas["google__update_event"]["end"]["description"]

    rule = (
        "For an all-day event the end date is EXCLUSIVE: pass the day after the last day "
        "(Nov 3 to Nov 5 -> end 2026-11-06)"
    )
    assert rule in create_end
    assert rule in update_end


# ── On a call, times are read and shown in the call's zone (PR #316 review) ───


async def test_on_a_call_create_and_get_show_times_in_the_calls_zone(fake_factory, fake):
    from pincer.core.clock import CALL_TIMEZONE_KEY

    on_call = {"timezone": "Europe/Kyiv", CALL_TIMEZONE_KEY: "Europe/Berlin"}

    created = await google__create_event(
        fake_factory, summary="Dentist", start="2026-11-12T14:00:00", end="2026-11-12T15:00:00", context=on_call
    )
    event_id, _link = _created(fake)
    got = await google__get_event(fake_factory, event_id=event_id, context=on_call)

    assert fake.event("primary", event_id)["start"] == {
        "dateTime": "2026-11-12T15:00:00+02:00",  # 14:00 Berlin, stored in the Kyiv calendar's offset
        "timeZone": "Europe/Berlin",
    }
    assert "Start: 2026-11-12T14:00:00+01:00 | End: 2026-11-12T15:00:00+01:00 (Europe/Berlin)" in created
    assert "Start:       2026-11-12T14:00:00+01:00" in got.splitlines()
    assert "Note:" not in created and "Note:" not in got


# ── Moving an event keeps its duration (pre-existing bug, in scope) ──────────


@pytest.mark.parametrize(
    ("context", "lookups"),
    [
        (None, 1),
        # On a call the times are read in the call's zone; the calendar's own zone is looked up once
        # for the zone an event without a stored one keeps.
        ({"timezone": "Europe/Kyiv", "call_timezone": "Europe/Berlin"}, 1),
    ],
)
async def test_an_update_resolves_the_calendar_zone_once(fake_factory, fake, monkeypatch, context, lookups):
    """PR #316 review: the zone was resolved per start/end key and again for the confirmation."""
    from pincer.integrations.google import tools_calendar

    fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")
    real = tools_calendar._labeled_zone
    calls: list[str] = []

    async def _counted(*args, **kwargs):
        calls.append("resolve")
        return await real(*args, **kwargs)

    monkeypatch.setattr(tools_calendar, "_labeled_zone", _counted)

    await google__update_event(
        fake_factory, event_id="evt1", start="2026-11-12T17:00:00", end="2026-11-12T18:00:00", context=context
    )

    assert fake.event("primary", "evt1")["start"]["timeZone"] == "Europe/Kiev"  # kept: the calendar's own zone
    assert len(calls) == lookups


async def test_moving_only_the_start_keeps_the_duration(fake_factory, fake):
    fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")

    result = await google__update_event(fake_factory, event_id="evt1", start="2026-11-12T17:00:00")

    [event] = fake.events_on("primary")
    assert (event["start"]["dateTime"], event["end"]["dateTime"]) == (
        "2026-11-12T17:00:00+02:00",
        "2026-11-12T18:00:00+02:00",
    )
    assert "Start: 2026-11-12T17:00:00+02:00 | End: 2026-11-12T18:00:00+02:00 (Europe/Kiev)" in result.splitlines()


async def test_moving_only_the_start_of_an_all_day_event_keeps_its_days(fake_factory, fake):
    fake.seed_all_day("primary", "Trip", "2026-11-20", "2026-11-23")

    await google__update_event(fake_factory, event_id="evt1", start="2026-11-25")

    [event] = fake.events_on("primary")
    assert (event["start"], event["end"]) == ({"date": "2026-11-25"}, {"date": "2026-11-28"})


async def test_changing_only_the_end_keeps_the_start(fake_factory, fake):
    fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")

    await google__update_event(fake_factory, event_id="evt1", end="2026-11-12T12:00:00")

    [event] = fake.events_on("primary")
    assert (event["start"]["dateTime"], event["end"]["dateTime"]) == (
        "2026-11-12T10:00:00+02:00",
        "2026-11-12T12:00:00+02:00",
    )


async def test_moving_between_all_day_and_timed_needs_an_end(fake_factory, fake):
    fake.seed_all_day("primary", "Trip", "2026-11-20", "2026-11-21")

    with pytest.raises(ValueError, match="needs both a new start and a new end"):
        await google__update_event(fake_factory, event_id="evt1", start="2026-11-25T10:00:00")

    assert fake.events_on("primary")[0]["start"] == {"date": "2026-11-20"}


# ── Update review fixes (FR1–FR5) ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("seed_all_day", "changes"),
    [
        (False, {"end": "2026-11-07"}),  # timed event, bare-date end
        (True, {"end": "2026-11-21T12:00:00"}),  # all-day event, timed end
        (False, {"start": "2026-11-13", "end": "2026-11-13T12:00:00"}),  # date start, timed end
    ],
)
async def test_mixed_all_day_and_timed_start_end_is_refused_before_writing(fake_factory, fake, seed_all_day, changes):
    if seed_all_day:
        fake.seed_all_day("primary", "Trip", "2026-11-20", "2026-11-21")
    else:
        fake.seed_event("primary", "Dentist", "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")

    with pytest.raises(ValueError, match="needs both a new start and a new end"):
        await google__update_event(fake_factory, event_id="evt1", **changes)

    assert fake.sent("events.update") == []


def _seed_flight(fake: FakeCalendarService) -> None:
    """Kyiv 10:00 → New York 14:00 (= 21:00 Kyiv): start and end in different zones."""
    body = {
        "summary": "Flight",
        "start": {"dateTime": "2026-11-12T10:00:00", "timeZone": "Europe/Kiev"},
        "end": {"dateTime": "2026-11-12T14:00:00", "timeZone": "America/New_York"},
    }
    fake.events().insert(calendarId="primary", body=body).execute()


async def test_moving_the_start_keeps_the_ends_own_zone(fake_factory, fake):
    _seed_flight(fake)

    await google__update_event(fake_factory, event_id="evt1", start="2026-11-13T10:00:00")

    [update] = fake.sent("events.update")
    assert update["body"]["end"] == {"dateTime": "2026-11-13T14:00:00-05:00", "timeZone": "America/New_York"}
    assert fake.event("primary", "evt1")["end"] == {
        "dateTime": "2026-11-13T21:00:00+02:00",
        "timeZone": "America/New_York",
    }


async def test_kept_duration_is_wall_clock_across_a_dst_change(fake_factory, fake):
    """Fri 09:00 → Mon 09:00 across 25 Oct (73 h elapsed) moved a week on still ends Mon 09:00."""
    fake.seed_event("primary", "Long weekend", "2026-10-23T09:00:00", "2026-10-26T09:00:00", time_zone="Europe/Kiev")

    await google__update_event(fake_factory, event_id="evt1", start="2026-10-30T09:00:00")

    event = fake.event("primary", "evt1")
    assert (event["start"]["dateTime"], event["end"]["dateTime"]) == (
        "2026-10-30T09:00:00+02:00",
        "2026-11-02T09:00:00+02:00",
    )


async def test_confirmation_marks_a_single_missing_stored_time(fake_factory, fake):
    def _response_without_end(event):
        event.pop("end", None)

    fake.on_store = _response_without_end

    result = await google__create_event(
        fake_factory, summary="Dentist", start="2026-11-12T10:00:00", end="2026-11-12T11:00:00"
    )

    assert "Start: 2026-11-12T10:00:00+02:00 | End: (stored times unavailable) (Europe/Kiev)" in result.splitlines()


async def test_start_only_move_of_a_zero_length_event_works(fake_factory, fake):
    """Measured live: Google stores end == start (10:00→10:00) and rejects only end < start."""
    fake.seed_event("primary", "Reminder", "2026-11-12T10:00:00+02:00", "2026-11-12T10:00:00+02:00")

    await google__update_event(fake_factory, event_id="evt1", start="2026-11-12T17:00:00")

    event = fake.event("primary", "evt1")
    assert (event["start"]["dateTime"], event["end"]["dateTime"]) == (
        "2026-11-12T17:00:00+02:00",
        "2026-11-12T17:00:00+02:00",
    )


def test_fake_rejects_an_end_before_the_start(fake):
    from googleapiclient.errors import HttpError

    with pytest.raises(HttpError) as raised:
        fake.seed_event("primary", "Backwards", "2026-11-12T11:00:00+02:00", "2026-11-12T10:00:00+02:00")

    assert raised.value.status_code == 400


def test_fake_freebusy_returns_nothing_for_an_inverted_range(fake):
    # 08:00–13:00 overlaps both bounds, so only the inverted-range rule can empty the result.
    fake.seed_event("primary", "Workshop", "2026-11-12T08:00:00+02:00", "2026-11-12T13:00:00+02:00")

    result = (
        fake.freebusy()
        .query(
            body={
                "timeMin": "2026-11-12T12:00:00+02:00",
                "timeMax": "2026-11-12T09:00:00+02:00",
                "items": [{"id": "primary"}],
            }
        )
        .execute()
    )

    assert result["calendars"]["primary"]["busy"] == []


# ── Agenda (briefing) lines for events that cross the day ───────────────────


def _timed(title: str, start: str, end: str) -> dict:
    return {"summary": title, "start": {"dateTime": start}, "end": {"dateTime": end}}


def test_agenda_dates_an_event_that_starts_and_ends_on_other_days() -> None:
    """A Mon 09:00 → Wed 17:00 conference in Tuesday's briefing is not "09:00–17:00"."""
    from datetime import date
    from zoneinfo import ZoneInfo

    from pincer.integrations.google.calendar_render import render_agenda

    conference = _timed("Conference", "2026-11-02T09:00:00+02:00", "2026-11-04T17:00:00+02:00")
    text = render_agenda([conference], ZoneInfo("Europe/Kyiv"), date(2026, 11, 3))
    assert text.splitlines()[1] == "  Mon 02 Nov 09:00–Wed 04 Nov 17:00  Conference"


def test_agenda_dates_only_the_end_that_falls_on_another_day() -> None:
    from datetime import date
    from zoneinfo import ZoneInfo

    from pincer.integrations.google.calendar_render import render_agenda

    zone, day = ZoneInfo("Europe/Kyiv"), date(2026, 11, 3)
    events = [
        _timed("Night shift", "2026-11-03T22:00:00+02:00", "2026-11-04T06:00:00+02:00"),
        _timed("Late call", "2026-11-03T23:00:00+02:00", "2026-11-04T00:00:00+02:00"),
        _timed("Standup", "2026-11-03T10:00:00+02:00", "2026-11-03T10:15:00+02:00"),
    ]
    assert render_agenda(events, zone, day).splitlines()[1:] == [
        "  22:00–Wed 04 Nov 06:00  Night shift",
        "  23:00–00:00  Late call",  # ending at midnight is still this day
        "  10:00–10:15  Standup",
    ]


async def test_get_shows_an_event_zone_with_the_same_offset_but_another_identity(fake_factory, fake):
    """Istanbul and Kyiv are both +03:00 in July, but Istanbul stays +03:00 in winter: a time
    rewritten in "the event's zone" would move. Only aliases of one zone (Kiev/Kyiv) are the same."""
    istanbul = fake.seed_event(
        "primary", "Ferry", "2026-07-15T10:00:00", "2026-07-15T11:00:00", time_zone="Europe/Istanbul"
    )
    alias = fake.seed_event("primary", "Lunch", "2026-07-15T12:00:00", "2026-07-15T13:00:00", time_zone="Europe/Kyiv")

    shown = (await google__get_event(fake_factory, event_id=istanbul)).splitlines()
    hidden = (await google__get_event(fake_factory, event_id=alias)).splitlines()

    assert "Start:       2026-07-15T10:00:00+03:00" in shown  # precondition: same offset as Kyiv in July
    assert "Event's own timezone: Europe/Istanbul" in shown
    assert not [line for line in hidden if line.startswith("Event's own timezone")]


async def test_list_and_search_lines_name_an_event_zone_that_is_not_the_calendars(fake_factory, fake):
    """An update keeps the event's own zone: list/search must show it when it differs."""
    fake.seed_event("primary", "Ferry", "2026-07-15T10:00:00", "2026-07-15T11:00:00", time_zone="Europe/Istanbul")
    fake.seed_event("primary", "Lunch", "2026-07-15T12:00:00", "2026-07-15T13:00:00", time_zone="Europe/Kyiv")

    listed = await google__list_events(fake_factory, time_min="2026-07-15", time_max="2026-07-15")
    found = await google__search_events(fake_factory, query="Ferry")

    for text in (listed, found):
        assert "  2026-07-15T10:00:00+03:00 → 2026-07-15T11:00:00+03:00 — Ferry | event zone Europe/Istanbul" in (
            text.splitlines()
        ), text
    lunch = [line for line in listed.splitlines() if "— Lunch" in line]
    assert lunch == ["  2026-07-15T12:00:00+03:00 → 2026-07-15T13:00:00+03:00 — Lunch"]  # an alias: no zone shown


async def test_voice_speech_still_reads_a_line_that_names_the_event_zone(fake_factory, fake):
    from pincer.voice import tool_speech

    fake.seed_event("primary", "Ferry", "2026-07-15T10:00:00", "2026-07-15T11:00:00", time_zone="Europe/Istanbul")
    listed = await google__list_events(fake_factory, time_min="2026-07-15", time_max="2026-07-15")
    assert "| event zone Europe/Istanbul" in listed  # precondition: the line carries the zone

    spoken = tool_speech.render("google__list_events", listed, "en")

    assert "Wednesday, July 15 at 10:00 AM: Ferry" in spoken, spoken
    assert "zone" not in spoken and "|" not in spoken
