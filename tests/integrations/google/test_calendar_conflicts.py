"""
Overlap guard on calendar writes (#307): a create, an update that moves an event, or a move
to another calendar, onto a busy time is not written — the model gets the collisions and must
ask the user first; ``allow_overlap=true`` writes anyway. The user's other writable, visible
calendars count too; a moved recurring series is checked occurrence by occurrence.

Driven through the real calendar tools (via the registry, with the tool context the agent
passes) against the stateful fake (Europe/Kiev primary calendar).
"""

from __future__ import annotations

import re

import pytest

from pincer.integrations.google.calendar_conflicts import CONFLICT_MARKER, MAX_LIST_PAGES, OwnEvent, blocking

pytestmark = pytest.mark.usefixtures("berlin_deployment", "instant_backoff")

DENTIST = {"summary": "Dentist", "start": "2026-11-12T15:00:00", "end": "2026-11-12T16:00:00"}


def _turn(turn_id: str, call_id: str = "toolu_1") -> dict[str, str]:
    return {
        "user_id": "u1",
        "pincer_user_id": "u1",
        "timezone": "Europe/Kyiv",
        "turn_id": turn_id,
        "tool_call_id": call_id,
    }


def _id(result: str) -> str:
    return re.search(r"^ID: (\S+)$", result, re.MULTILINE).group(1)


async def _create(registry, turn: str = "turn-b", **overrides) -> str:
    return await registry.execute("google__create_event", {**DENTIST, **overrides}, context=_turn(turn))


@pytest.fixture
def standup(fake) -> str:
    """A busy 15:30–16:30 Kyiv event made elsewhere, overlapping DENTIST's second half."""
    return fake.seed_event("primary", "Standup", "2026-11-12T15:30:00+02:00", "2026-11-12T16:30:00+02:00")


# ── create ───────────────────────────────────────────────────────────────────


async def test_create_over_a_busy_event_is_refused_and_not_written(fake_registry, fake, standup):
    result = await _create(fake_registry)

    assert result.startswith(CONFLICT_MARKER)
    assert "Standup" in result
    assert f"ID: {standup}" in result
    assert "2026-11-12T15:30:00+02:00" in result  # shown in the calendar's zone, like list
    assert "allow_overlap=true" in result
    assert [e["summary"] for e in fake.events_on("primary")] == ["Standup"]
    assert not [name for name, _kw in fake.calls if name == "events.insert"]


async def test_create_with_allow_overlap_writes_next_to_the_busy_event(fake_registry, fake, standup):
    result = await _create(fake_registry, allow_overlap=True)

    assert result.startswith("Event created: 'Dentist'")
    assert sorted(e["summary"] for e in fake.events_on("primary")) == ["Dentist", "Standup"]


async def test_an_event_ending_when_the_new_one_starts_is_not_a_conflict(fake_registry, fake):
    fake.seed_event("primary", "Lunch", "2026-11-12T14:00:00+02:00", "2026-11-12T15:00:00+02:00")

    result = await _create(fake_registry)

    assert result.startswith("Event created: 'Dentist'")


@pytest.mark.parametrize(
    "change",
    [
        {"transparency": "transparent"},
        {"attendees": [{"email": "owner@example.com", "self": True, "responseStatus": "declined"}]},
        {"eventType": "workingLocation"},
        {"eventType": "birthday"},
    ],
    ids=["marked-free", "declined-by-owner", "working-location", "birthday"],
)
async def test_free_or_declined_events_do_not_block(fake_registry, fake, standup, change):
    fake.event("primary", standup).update(change)

    result = await _create(fake_registry)

    assert result.startswith("Event created: 'Dentist'")


async def test_a_deleted_event_does_not_block(fake_registry, fake, standup):
    await fake_registry.execute("google__delete_event", {"event_id": standup}, context=_turn("turn-a"))

    result = await _create(fake_registry)

    assert result.startswith("Event created: 'Dentist'")


async def test_an_all_day_busy_event_blocks_a_timed_create(fake_registry, fake):
    await fake_registry.execute(
        "google__create_event",
        {"summary": "Conference", "start": "2026-11-12", "end": "2026-11-13"},
        context=_turn("turn-a"),
    )

    result = await _create(fake_registry)

    assert result.startswith(CONFLICT_MARKER)
    assert "Conference" in result


async def test_a_timed_event_blocks_an_all_day_create(fake_registry, fake, standup):
    result = await _create(fake_registry, summary="Day off", start="2026-11-12", end="2026-11-13")

    assert result.startswith(CONFLICT_MARKER)
    assert "Standup" in result


async def test_a_same_turn_re_call_finds_its_event_instead_of_colliding_with_it(fake_registry, fake):
    first = await _create(fake_registry, turn="turn-a")
    again = await _create(fake_registry, turn="turn-a")

    assert first.startswith("Event created: 'Dentist'")
    assert again.startswith("Event already created: 'Dentist'")
    assert len(fake.events_on("primary")) == 1


async def test_the_same_booking_in_a_later_turn_is_an_overlap(fake_registry, fake):
    """Dedup is per turn: asked again later, the identical booking would double-book."""
    await _create(fake_registry, turn="turn-a")

    later = await _create(fake_registry, turn="turn-b")

    assert later.startswith(CONFLICT_MARKER)
    assert len(fake.events_on("primary")) == 1


WORK = "work@group.calendar.google.com"


async def test_a_busy_event_on_another_of_the_users_calendars_blocks(fake_registry, fake):
    fake.add_calendar(WORK, "Europe/Berlin")
    fake.seed_event(WORK, "Standup", "2026-11-12T14:30:00+01:00", "2026-11-12T15:30:00+01:00")

    result = await _create(fake_registry)

    assert result.startswith(CONFLICT_MARKER)
    assert f"Standup [calendar: {WORK}]" in result
    assert fake.events_on("primary") == []


@pytest.mark.parametrize(
    "calendar", [{"access_role": "reader"}, {"selected": False}], ids=["read-only", "hidden-in-the-list"]
)
async def test_a_read_only_or_hidden_calendar_does_not_block(fake_registry, fake, calendar):
    """Subscriptions (holidays, a colleague's shared calendar) are not the user's own time."""
    fake.add_calendar(WORK, "Europe/Kiev", **calendar)
    fake.seed_event(WORK, "Standup", "2026-11-12T15:30:00+02:00", "2026-11-12T16:30:00+02:00")

    result = await _create(fake_registry)

    assert result.startswith("Event created: 'Dentist'")


async def test_the_events_copy_on_another_calendar_is_not_a_conflict(fake_registry, fake):
    """An invitation shows on the organizer's and the attendee's calendar with one iCalUID."""
    fake.add_calendar(WORK, "Europe/Kiev")
    dentist = _id(await _create(fake_registry, start="2026-11-12T10:00:00", end="2026-11-12T11:00:00"))
    fake.event("primary", dentist)["iCalUID"] = "meeting-1@google.com"
    copy_id = fake.seed_event(WORK, "Dentist", "2026-11-12T16:00:00+02:00", "2026-11-12T17:00:00+02:00")
    fake.event(WORK, copy_id)["iCalUID"] = "meeting-1@google.com"

    result = await fake_registry.execute(
        "google__update_event", {"event_id": dentist, "start": "2026-11-12T16:00:00"}, context=_turn("turn-c")
    )

    assert result.startswith("Event updated: 'Dentist'")


async def test_a_conflict_past_the_first_page_is_found(fake_registry, fake):
    """Free events fill the first page of the listing; the busy one comes after them."""
    for _ in range(260):
        free = fake.seed_event("primary", "Focus", "2026-11-12T14:00:00+02:00", "2026-11-12T15:30:00+02:00")
        fake.event("primary", free)["transparency"] = "transparent"
    fake.seed_event("primary", "Standup", "2026-11-12T15:45:00+02:00", "2026-11-12T16:30:00+02:00")

    result = await _create(fake_registry)

    assert result.startswith(CONFLICT_MARKER)
    assert "Standup" in result
    pages = [kw for kw in fake.sent("events.list") if kw["calendarId"] == "primary"]
    assert 1 < len(pages) <= MAX_LIST_PAGES


# ── update ───────────────────────────────────────────────────────────────────


async def test_moving_an_event_onto_a_busy_time_is_refused_and_not_written(fake_registry, fake, standup):
    dentist = _id(await _create(fake_registry, start="2026-11-12T10:00:00", end="2026-11-12T11:00:00"))

    result = await fake_registry.execute(
        "google__update_event", {"event_id": dentist, "start": "2026-11-12T16:00:00"}, context=_turn("turn-c")
    )

    assert result.startswith(CONFLICT_MARKER)
    assert "Standup" in result
    assert fake.event("primary", dentist)["start"]["dateTime"].startswith("2026-11-12T10:00:00")
    assert not [name for name, _kw in fake.calls if name == "events.update"]


async def test_moving_onto_a_busy_time_with_allow_overlap_writes(fake_registry, fake, standup):
    dentist = _id(await _create(fake_registry, start="2026-11-12T10:00:00", end="2026-11-12T11:00:00"))

    result = await fake_registry.execute(
        "google__update_event",
        {"event_id": dentist, "start": "2026-11-12T16:00:00", "allow_overlap": True},
        context=_turn("turn-c"),
    )

    assert result.startswith("Event updated: 'Dentist'")
    assert fake.event("primary", dentist)["start"]["dateTime"].startswith("2026-11-12T16:00:00")


async def test_shifting_an_event_within_its_own_slot_does_not_collide_with_itself(fake_registry, fake):
    dentist = _id(await _create(fake_registry))

    result = await fake_registry.execute(
        "google__update_event", {"event_id": dentist, "start": "2026-11-12T15:30:00"}, context=_turn("turn-c")
    )

    assert result.startswith("Event updated: 'Dentist'")


async def test_an_update_that_keeps_the_time_is_not_checked(fake_registry, fake, standup):
    dentist = _id(await _create(fake_registry, allow_overlap=True))
    fake.calls.clear()

    result = await fake_registry.execute(
        "google__update_event", {"event_id": dentist, "summary": "Dentist (Dr. Lee)"}, context=_turn("turn-c")
    )

    assert result.startswith("Event updated: 'Dentist (Dr. Lee)'")
    assert not [name for name, _kw in fake.calls if name == "events.list"]


# ── recurring series ─────────────────────────────────────────────────────────


@pytest.fixture
def weekly(fake) -> str:
    """A weekly 10:00–11:00 series with two upcoming occurrences (12th and 19th)."""
    series = fake.seed_event("primary", "Weekly sync", "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")
    fake.event("primary", series)["recurrence"] = ["RRULE:FREQ=WEEKLY;COUNT=2"]
    fake.seed_occurrence("primary", series, "2026-11-12T10:00:00+02:00", "2026-11-12T11:00:00+02:00")
    fake.seed_occurrence("primary", series, "2026-11-19T10:00:00+02:00", "2026-11-19T11:00:00+02:00")
    return series


@pytest.fixture(autouse=True)
def _now_before_the_series(monkeypatch):
    """Occurrences are read from "now" on: pin now before 2026-11-12."""
    from datetime import UTC, datetime

    import pincer.integrations.google.calendar_conflicts as conflicts

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 1, tzinfo=tz or UTC)

    monkeypatch.setattr(conflicts, "datetime", _Frozen)


async def test_moving_a_series_checks_a_later_occurrence(fake_registry, fake, weekly):
    """The first occurrence's new time is free; the second one's (19th, 15:00) is not."""
    fake.seed_event("primary", "Review", "2026-11-19T15:00:00+02:00", "2026-11-19T16:00:00+02:00")

    result = await fake_registry.execute(
        "google__update_event", {"event_id": weekly, "start": "2026-11-12T15:00:00"}, context=_turn("turn-c")
    )

    assert result.startswith(CONFLICT_MARKER)
    assert "Review" in result
    assert "Weekly sync" not in result  # its own occurrences never collide with it
    assert fake.event("primary", weekly)["start"]["dateTime"].startswith("2026-11-12T10:00:00")


async def test_moving_a_series_to_a_free_time_writes(fake_registry, fake, weekly):
    result = await fake_registry.execute(
        "google__update_event", {"event_id": weekly, "start": "2026-11-12T15:00:00"}, context=_turn("turn-c")
    )

    assert result.startswith("Event updated: 'Weekly sync'")


# ── move to another calendar ─────────────────────────────────────────────────


async def test_moving_an_event_onto_a_busy_calendar_is_refused(fake_registry, fake, standup):
    fake.add_calendar(WORK, "Europe/Kiev")
    dentist = _id(await _create(fake_registry, start="2026-11-12T10:00:00", end="2026-11-12T11:00:00"))
    fake.seed_event(WORK, "Planning", "2026-11-12T10:30:00+02:00", "2026-11-12T11:30:00+02:00")

    result = await fake_registry.execute(
        "google__move_event", {"event_id": dentist, "destination_calendar_id": WORK}, context=_turn("turn-c")
    )

    assert result.startswith(CONFLICT_MARKER)
    assert "Planning" in result
    assert "Standup" not in result  # only the destination calendar is checked
    assert dentist in fake.calendar("primary")["events"]


async def test_moving_an_event_with_allow_overlap_moves_it(fake_registry, fake):
    fake.add_calendar(WORK, "Europe/Kiev")
    dentist = _id(await _create(fake_registry, start="2026-11-12T10:00:00", end="2026-11-12T11:00:00"))
    fake.seed_event(WORK, "Planning", "2026-11-12T10:30:00+02:00", "2026-11-12T11:30:00+02:00")

    result = await fake_registry.execute(
        "google__move_event",
        {"event_id": dentist, "destination_calendar_id": WORK, "allow_overlap": True},
        context=_turn("turn-c"),
    )

    assert result.startswith(f"Event {dentist} moved to {WORK}")


async def test_moving_an_event_to_a_free_calendar_moves_it(fake_registry, fake):
    fake.add_calendar(WORK, "Europe/Kiev")
    dentist = _id(await _create(fake_registry))

    result = await fake_registry.execute(
        "google__move_event", {"event_id": dentist, "destination_calendar_id": WORK}, context=_turn("turn-c")
    )

    assert result.startswith(f"Event {dentist} moved to {WORK}")


# ── blocking() ───────────────────────────────────────────────────────────────


def test_blocking_skips_the_event_itself_and_its_recurring_instances():
    events = [
        {"id": "series1_20261112T130000Z", "recurringEventId": "series1"},
        {"id": "series1"},
        {"id": "other"},
    ]

    assert [e["id"] for e in blocking(events, OwnEvent(ids=frozenset({"series1"})))] == ["other"]


def test_blocking_keeps_a_tentative_or_accepted_event():
    events = [
        {"id": "a", "attendees": [{"self": True, "responseStatus": "tentative"}]},
        {
            "id": "b",
            "attendees": [{"self": False, "responseStatus": "declined"}, {"self": True, "responseStatus": "accepted"}],
        },
    ]

    assert [e["id"] for e in blocking(events)] == ["a", "b"]


# ── one wording for both providers ───────────────────────────────────────────


@pytest.mark.parametrize(
    "name", ["CONFLICT_MARKER", "ALLOW_OVERLAP_DESCRIPTION", "OVERLAP_RULE", "OVERLAP_INSTRUCTION"]
)
def test_outlook_tells_the_model_the_same_as_google(name):
    """ms365-mcp is a separate package and keeps its own copy: the model must see one contract."""
    outlook = pytest.importorskip("ms365.calendar_conflicts")
    from pincer.integrations.google import calendar_conflicts as google

    assert getattr(outlook, name) == getattr(google, name)
