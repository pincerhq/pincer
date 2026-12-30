"""Tests for MS365 calendar tools — one test per tool."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from ms365.graph_client import GraphClient
from ms365.tools_calendar import (
    outlook__accept_event,
    outlook__check_availability,
    outlook__create_event,
    outlook__create_online_meeting,
    outlook__decline_event,
    outlook__delete_event,
    outlook__get_event,
    outlook__list_calendars,
    outlook__list_events,
    outlook__search_events,
    outlook__tentative_event,
    outlook__update_event,
    register_calendar_tools,
)


@pytest.mark.asyncio
async def test_list_calendars(mock_client: MagicMock) -> None:
    mock_client.get.return_value = {"value": [{"id": "cal-1", "name": "My Calendar", "color": "auto"}]}
    result = await outlook__list_calendars(mock_client)
    assert "My Calendar" in result
    assert "1 calendar(s)" in result


@pytest.mark.asyncio
async def test_list_events(mock_client: MagicMock) -> None:
    mock_client.get.return_value = {
        "value": [
            {
                "id": "evt-1",
                "subject": "Team Standup",
                "start": {"dateTime": "2026-03-27T09:00:00"},
                "end": {"dateTime": "2026-03-27T09:30:00"},
                "organizer": {"emailAddress": {"name": "Alice"}},
                "location": {"displayName": "Room A"},
                "isOnlineMeeting": False,
            }
        ]
    }
    result = await outlook__list_events(mock_client)
    assert "Team Standup" in result
    assert "1 event(s)" in result


@pytest.mark.asyncio
async def test_get_event(mock_client: MagicMock) -> None:
    mock_client.get.return_value = {
        "id": "evt-1",
        "subject": "Budget Review",
        "start": {"dateTime": "2026-03-27T14:00:00", "timeZone": "UTC"},
        "end": {"dateTime": "2026-03-27T15:00:00", "timeZone": "UTC"},
        "location": {"displayName": "Conference Room"},
        "body": {"content": "Review Q3 budget numbers"},
        "showAs": "busy",
        "organizer": {"emailAddress": {"name": "Bob", "address": "bob@example.com"}},
        "isOnlineMeeting": False,
        "attendees": [
            {"emailAddress": {"name": "Carol", "address": "carol@example.com"}, "status": {"response": "accepted"}}
        ],
    }
    result = await outlook__get_event(mock_client, event_id="evt-1")
    assert "Budget Review" in result
    assert "Conference Room" in result
    assert "carol@example.com" in result


@pytest.mark.asyncio
async def test_search_events(mock_client: MagicMock) -> None:
    mock_client.get.return_value = {
        "value": [
            {
                "id": "evt-2",
                "subject": "Sprint Planning",
                "start": {"dateTime": "2026-03-28T10:00:00"},
                "end": {"dateTime": "2026-03-28T11:00:00"},
                "organizer": {"emailAddress": {"name": "Dave"}},
                "location": {},
            }
        ]
    }
    result = await outlook__search_events(mock_client, query="Sprint")
    assert "Sprint Planning" in result


@pytest.mark.asyncio
async def test_check_availability(mock_client: MagicMock) -> None:
    mock_client.post.return_value = {
        "value": [
            {
                "scheduleId": "alice@example.com",
                "scheduleItems": [
                    {
                        "start": {"dateTime": "2026-03-27T14:00:00"},
                        "end": {"dateTime": "2026-03-27T15:00:00"},
                        "status": "busy",
                        "subject": "Meeting",
                    }
                ],
            }
        ]
    }
    result = await outlook__check_availability(mock_client, emails="alice@example.com")
    assert "alice@example.com" in result
    assert "busy" in result


@pytest.mark.asyncio
async def test_create_event(mock_client: MagicMock) -> None:
    mock_client.post.return_value = {"id": "new-evt", "onlineMeeting": None}
    result = await outlook__create_event(
        mock_client, subject="Review Meeting", start="2026-03-28T14:00:00", end="2026-03-28T15:00:00"
    )
    assert "Event created" in result
    assert "Review Meeting" in result
    assert "new-evt" in result


@pytest.mark.asyncio
async def test_update_event(mock_client: MagicMock) -> None:
    mock_client.patch.return_value = {}
    result = await outlook__update_event(mock_client, event_id="evt-1", subject="Updated Meeting")
    assert "updated" in result


def test_update_description_asks_for_a_missing_new_time() -> None:
    registry = MagicMock()
    register_calendar_tools(registry, AsyncMock())
    (text,) = [
        c.kwargs["description"] for c in registry.register.call_args_list if c.kwargs["name"] == "outlook__update_event"
    ]
    assert "without saying the new time" in text
    assert "never pick a time yourself" in text
    assert "move my appointment tomorrow" in text  # the day it is on, or the new one?


@pytest.mark.asyncio
async def test_delete_event(mock_client: MagicMock) -> None:
    mock_client.delete.return_value = {}
    result = await outlook__delete_event(mock_client, event_id="evt-1")
    assert "deleted" in result


@pytest.mark.asyncio
async def test_accept_event(mock_client: MagicMock) -> None:
    mock_client.post.return_value = {}
    result = await outlook__accept_event(mock_client, event_id="evt-1")
    assert "accepted" in result


@pytest.mark.asyncio
async def test_decline_event(mock_client: MagicMock) -> None:
    mock_client.post.return_value = {}
    result = await outlook__decline_event(mock_client, event_id="evt-1")
    assert "declined" in result


@pytest.mark.asyncio
async def test_tentative_event(mock_client: MagicMock) -> None:
    mock_client.post.return_value = {}
    result = await outlook__tentative_event(mock_client, event_id="evt-1")
    assert "tentatively accepted" in result


@pytest.mark.asyncio
async def test_create_online_meeting(mock_client: MagicMock) -> None:
    mock_client.post.return_value = {
        "id": "meeting-1",
        "joinWebUrl": "https://teams.microsoft.com/l/meetup-join/123",
    }
    result = await outlook__create_online_meeting(
        mock_client, subject="Team Sync", start="2026-03-28T10:00:00Z", end="2026-03-28T10:30:00Z"
    )
    assert "Team Sync" in result
    assert "teams.microsoft.com" in result


# ── Overlap guard (#307) ──────────────────────────────────────────────────────

_BUSY = {
    "id": "evt-busy",
    "subject": "Dentist",
    "start": {"dateTime": "2026-03-28T14:30:00.0000000", "timeZone": "Europe/Berlin"},
    "end": {"dateTime": "2026-03-28T15:30:00.0000000", "timeZone": "Europe/Berlin"},
    "showAs": "busy",
    "isCancelled": False,
}
_WORK = {"id": "cal-work", "name": "Work", "isDefaultCalendar": False, "canEdit": True}


Events = Iterable[dict[str, Any]]


def _graph(
    mock_client: MagicMock,
    *,
    default: Events = (),
    work: Events = (),
    calendars: Events = (),
    instances: Events = (),
) -> list[tuple[str, Any, Any]]:
    """Route ``paginate`` by path; returns the list of (path, params, headers) it was asked for."""
    asked: list[tuple[str, Any, Any]] = []

    async def paginate(
        path: str, params: Any = None, max_items: int = 100, headers: Any = None
    ) -> list[dict[str, Any]]:
        asked.append((path, params, headers))
        if path == "/me/calendars":
            return list(calendars)
        if path == "/me/calendarView":
            return list(default)
        if path == "/me/calendars/cal-work/calendarView":
            return list(work)
        if path.endswith("/instances"):
            return list(instances)
        raise AssertionError(path)

    mock_client.paginate.side_effect = paginate
    return asked


async def test_create_over_a_busy_event_is_refused_and_not_written(mock_client: MagicMock) -> None:
    asked = _graph(mock_client, default=[_BUSY])
    result = await outlook__create_event(
        mock_client, subject="Review", start="2026-03-28T14:00:00", end="2026-03-28T15:00:00", timezone="Europe/Berlin"
    )
    assert result.startswith("NOT SAVED")
    assert "Dentist" in result
    assert "allow_overlap=true" in result
    mock_client.post.assert_not_called()
    path, params, headers = asked[-1]
    assert headers == {"Prefer": 'outlook.timezone="Europe/Berlin"'}  # times come back as Berlin wall clock
    assert params["startDateTime"] < "2026-03-28T14:00:00" < "2026-03-28T15:00:00" < params["endDateTime"]


async def test_a_windows_zone_name_is_compared_in_that_zone(mock_client: MagicMock) -> None:
    """Graph accepts Windows zone names; the guard compares wall clocks, so it needs no conversion."""
    asked = _graph(mock_client, default=[_BUSY])
    result = await outlook__create_event(
        mock_client,
        subject="Review",
        start="2026-03-28T14:00:00",
        end="2026-03-28T15:00:00",
        timezone="W. Europe Standard Time",
    )
    assert result.startswith("NOT SAVED")
    assert asked[-1][2] == {"Prefer": 'outlook.timezone="W. Europe Standard Time"'}


async def test_an_event_ending_when_the_new_one_starts_is_not_a_conflict(mock_client: MagicMock) -> None:
    _graph(mock_client, default=[_BUSY])
    mock_client.post.return_value = {"id": "new-evt"}
    result = await outlook__create_event(
        mock_client, subject="Review", start="2026-03-28T15:30:00", end="2026-03-28T16:00:00", timezone="Europe/Berlin"
    )
    assert result.startswith("Event created")


async def test_a_busy_event_on_another_editable_calendar_blocks(mock_client: MagicMock) -> None:
    _graph(mock_client, work=[_BUSY], calendars=[{"id": "def", "isDefaultCalendar": True, "canEdit": True}, _WORK])
    result = await outlook__create_event(
        mock_client, subject="Review", start="2026-03-28T14:00:00", end="2026-03-28T15:00:00", timezone="Europe/Berlin"
    )
    assert result.startswith("NOT SAVED")
    assert "Dentist [calendar: Work]" in result


async def test_a_read_only_calendar_is_not_checked(mock_client: MagicMock) -> None:
    asked = _graph(mock_client, calendars=[{**_WORK, "canEdit": False}])
    mock_client.post.return_value = {"id": "new-evt"}
    await outlook__create_event(mock_client, subject="Review", start="2026-03-28T14:00", end="2026-03-28T15:00")
    assert [path for path, _p, _h in asked] == ["/me/calendars", "/me/calendarView"]


async def test_create_with_allow_overlap_writes_without_checking(mock_client: MagicMock) -> None:
    mock_client.post.return_value = {"id": "new-evt"}
    result = await outlook__create_event(
        mock_client, subject="Review", start="2026-03-28T14:00:00", end="2026-03-28T15:00:00", allow_overlap=True
    )
    assert result.startswith("Event created")
    mock_client.paginate.assert_not_called()


@pytest.mark.parametrize(
    "listed",
    [
        {**_BUSY, "showAs": "free"},
        {**_BUSY, "isCancelled": True},
        {**_BUSY, "responseStatus": {"response": "declined"}},
    ],
    ids=["free", "cancelled", "declined"],
)
async def test_free_cancelled_or_declined_events_do_not_block(mock_client: MagicMock, listed: dict[str, Any]) -> None:
    _graph(mock_client, default=[listed])
    mock_client.post.return_value = {"id": "new-evt"}
    result = await outlook__create_event(
        mock_client, subject="Review", start="2026-03-28T14:00", end="2026-03-28T15:00", timezone="Europe/Berlin"
    )
    assert result.startswith("Event created")


_STORED = {
    "start": {"dateTime": "2026-03-28T09:00:00.0000000"},
    "end": {"dateTime": "2026-03-28T10:00:00.0000000"},
    "type": "singleInstance",
}


async def test_update_with_only_a_start_keeps_the_events_length(mock_client: MagicMock) -> None:
    _graph(mock_client)
    mock_client.get.return_value = _STORED
    await outlook__update_event(mock_client, event_id="evt-1", start="2026-03-28T16:00:00", timezone="Europe/Berlin")
    patch = mock_client.patch.call_args.kwargs["json"]
    assert patch["start"] == {"dateTime": "2026-03-28T16:00:00", "timeZone": "Europe/Berlin"}
    assert patch["end"] == {"dateTime": "2026-03-28T17:00:00", "timeZone": "Europe/Berlin"}


async def test_update_onto_a_busy_event_is_refused(mock_client: MagicMock) -> None:
    _graph(mock_client, default=[_BUSY])
    mock_client.get.return_value = _STORED
    result = await outlook__update_event(
        mock_client, event_id="evt-1", start="2026-03-28T14:00:00", timezone="Europe/Berlin"
    )
    assert result.startswith("NOT SAVED")
    mock_client.patch.assert_not_called()


async def test_update_does_not_collide_with_itself_or_its_copies(mock_client: MagicMock) -> None:
    _graph(
        mock_client,
        default=[{**_BUSY, "id": "evt-1"}, {**_BUSY, "id": "copy", "iCalUId": "uid-1"}],
    )
    mock_client.get.return_value = {**_STORED, "iCalUId": "uid-1"}
    result = await outlook__update_event(
        mock_client, event_id="evt-1", start="2026-03-28T14:00:00", end="2026-03-28T15:00:00", timezone="Europe/Berlin"
    )
    assert "updated" in result


async def test_moving_a_series_checks_each_upcoming_occurrence(mock_client: MagicMock) -> None:
    """09:00 → 14:00: the first occurrence's new time is free, the second one's is not."""
    busy_next_week = {
        **_BUSY,
        "start": {"dateTime": "2026-04-04T14:30:00.0000000"},
        "end": {"dateTime": "2026-04-04T15:30:00.0000000"},
    }
    occurrences = [
        {"start": {"dateTime": "2026-03-28T09:00:00.0000000"}, "end": {"dateTime": "2026-03-28T10:00:00.0000000"}},
        {"start": {"dateTime": "2026-04-04T09:00:00.0000000"}, "end": {"dateTime": "2026-04-04T10:00:00.0000000"}},
    ]
    _graph(mock_client, default=[busy_next_week], instances=occurrences)
    mock_client.get.return_value = {**_STORED, "type": "seriesMaster"}
    result = await outlook__update_event(
        mock_client, event_id="evt-1", start="2026-03-28T14:00:00", timezone="Europe/Berlin"
    )
    assert result.startswith("NOT SAVED")
    mock_client.patch.assert_not_called()


async def test_start_only_keeps_the_length_with_allow_overlap_too(mock_client: MagicMock) -> None:
    mock_client.get.return_value = _STORED
    await outlook__update_event(
        mock_client, event_id="evt-1", start="2026-03-28T16:00:00", timezone="Europe/Berlin", allow_overlap=True
    )
    assert mock_client.patch.call_args.kwargs["json"]["end"] == {
        "dateTime": "2026-03-28T17:00:00",
        "timeZone": "Europe/Berlin",
    }
    mock_client.paginate.assert_not_called()


async def test_resending_the_same_times_is_not_refused(mock_client: MagicMock) -> None:
    """The user already accepted this overlap: a title edit that re-sends the times must not ask again."""
    _graph(mock_client, default=[_BUSY])
    mock_client.get.return_value = {**_STORED, "start": _BUSY["start"], "end": _BUSY["end"]}
    result = await outlook__update_event(
        mock_client,
        event_id="evt-1",
        subject="Review 2",
        start="2026-03-28T14:30:00",
        end="2026-03-28T15:30:00",
        timezone="Europe/Berlin",
    )
    assert "updated" in result


async def test_an_odd_allow_overlap_value_keeps_the_check_on(mock_client: MagicMock) -> None:
    _graph(mock_client, default=[_BUSY])
    odd: Any = "false"
    result = await outlook__create_event(
        mock_client,
        subject="Review",
        start="2026-03-28T14:00:00",
        end="2026-03-28T15:00:00",
        timezone="Europe/Berlin",
        allow_overlap=odd,
    )
    assert result.startswith("NOT SAVED")


async def test_more_events_than_the_cap_is_refused(mock_client: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ms365.calendar_conflicts.MAX_EVENTS_PER_CALENDAR", 2)
    _graph(mock_client, default=[{**_BUSY, "showAs": "free"}] * 3)
    result = await outlook__create_event(
        mock_client, subject="Review", start="2026-03-28T14:00", end="2026-03-28T15:00"
    )
    assert result.startswith("NOT SAVED — the calendars could not be fully checked")
    mock_client.post.assert_not_called()


async def test_a_failed_next_page_is_refused(mock_auth: MagicMock) -> None:
    """The first calendarView page is clean, the next one fails: the write must not go ahead."""
    sent: list[str] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}")
        if "skiptoken" in str(request.url):
            assert request.headers["Prefer"] == 'outlook.timezone="UTC"'
            return httpx.Response(503, text="unavailable")
        if request.url.path.endswith("/calendarView"):
            next_link = "https://graph.microsoft.com/v1.0/me/calendarView?$skiptoken=2"
            return httpx.Response(200, json={"value": [], "@odata.nextLink": next_link})
        return httpx.Response(200, json={"value": []})

    client = GraphClient(mock_auth)
    client._client = httpx.AsyncClient(
        base_url="https://graph.microsoft.com/v1.0", transport=httpx.MockTransport(_handle)
    )
    result = await outlook__create_event(client, subject="Review", start="2026-03-28T14:00", end="2026-03-28T15:00")
    await client.close()

    assert result.startswith("NOT SAVED — the calendars could not be fully checked")
    assert not any(line.startswith("POST") for line in sent)
