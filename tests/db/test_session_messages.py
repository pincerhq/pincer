"""Session messages as rows (`pincer_session_messages`, issue #406), on both dialects.

What the move from one JSON list to a row per message must keep: the history's order, every message's
provider output (`raw`) and tool calls exactly as written (they are sent to the LLM again, and the
latest replayable output and compaction window are found by position), and saves that write only what
changed.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from pincer.core.agent import _sanitize_tool_pairs
from pincer.core.session import Session, SessionManager
from pincer.db.engine import get_engine
from pincer.db.ids import new_id, uuid7_after, uuid7_at, uuid7_ms
from pincer.db.session import session_scope
from pincer.db.types import epoch_ms, from_epoch_ms, from_epoch_seconds, utc_text
from pincer.llm.base import LLMMessage, MessageRole, ToolCall
from pincer.llm.openai_responses import last_window_index
from pincer.llm.replay import replayable_raw
from pincer.models.identity import IdentityProfile
from pincer.models.sessions import ChatSession, SessionImage, SessionMessage
from pincer.repositories.sessions import SessionMessageRepository, SessionRepository
from pincer.services.sessions import MessageChanges, SessionService

_TABLES = [IdentityProfile.__table__, ChatSession.__table__, SessionMessage.__table__, SessionImage.__table__]
_WIRE = "anthropic:claude-x"
_OPENAI = "openai:gpt-x"
_CONVERSATION = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
async def url(db_url: str):
    engine = get_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: IdentityProfile.metadata.drop_all(c, tables=_TABLES))
        await conn.run_sync(lambda c: IdentityProfile.metadata.create_all(c, tables=_TABLES))
    yield db_url
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: IdentityProfile.metadata.drop_all(c, tables=_TABLES))


def manager_on(url: str) -> SessionManager:
    manager = SessionManager(Path())
    manager._service = SessionService(url)
    return manager


async def reload(url: str, user_id: str = "alice", channel: str = "web") -> Session:
    """The session as a fresh process reads it."""
    return await manager_on(url).get_or_create(user_id, channel)


def spy_saves(manager: SessionManager) -> list[MessageChanges]:
    saves: list[MessageChanges] = []
    real = manager._store.save

    async def spy(**kwargs: Any) -> None:
        saves.append(kwargs["messages"])
        await real(**kwargs)

    manager._store.save = spy  # type: ignore[method-assign]
    return saves


def thinking_reply(n: int, *, tool: ToolCall | None = None) -> LLMMessage:
    """An assistant message as a provider's response leaves it: text, maybe a call, and the raw output."""
    raw: list[dict[str, Any]] = [{"type": "thinking", "thinking": f"thought {n}", "signature": f"SIG{n}"}]
    if tool is not None:
        raw.append({"type": "tool_use", "id": tool.id, "name": tool.name, "input": tool.arguments})
    else:
        raw.append({"type": "text", "text": f"answer {n}"})
    return LLMMessage(
        role=MessageRole.ASSISTANT,
        content="" if tool else f"answer {n}",
        tool_calls=[tool] if tool else [],
        raw=raw,
        wire=_WIRE,
    )


def window(n: int) -> LLMMessage:
    """An OpenAI compaction window: a system message whose raw output is the encrypted compaction item."""
    return LLMMessage(
        role=MessageRole.SYSTEM,
        content="[compacted]",
        raw=[{"type": "compaction", "id": f"cmp_{n}", "encrypted_content": f"ENC{n}"}],
        wire=_OPENAI,
    )


def user(text: str) -> LLMMessage:
    return LLMMessage(role=MessageRole.USER, content=text)


async def rows_of(url: str, session_id: str) -> list[SessionMessage]:
    """The session's live rows: its model history."""
    async with session_scope(url) as session:
        row = await SessionRepository(session).get_by(session_id=session_id)
        assert row is not None
        return list(await SessionMessageRepository(session).for_session(row.id))


async def all_rows_of(url: str, session_id: str) -> list[SessionMessage]:
    """Every row of the session, retired ones included, in order."""
    async with session_scope(url) as session:
        row = await SessionRepository(session).get_by(session_id=session_id)
        assert row is not None
        stmt = (
            sa.select(SessionMessage)
            .where(SessionMessage.session_id == row.id)
            .order_by(SessionMessage.created_at, SessionMessage.id)
        )
        return list((await session.exec(stmt)).scalars().all())


# ── ids and times ────────────────────────────────────────────────────


def test_an_id_after_another_in_the_same_millisecond_sorts_after_it_and_keeps_the_millisecond():
    first = uuid7_at(1_000, 7)
    after = uuid7_after(1_000, first)
    assert (uuid7_ms(after), after > first) == (1_000, True)
    assert uuid7_ms(uuid7_after(2_000, first)) == 2_000  # a later millisecond starts over
    earlier = uuid7_after(500, first)  # cannot carry 500 and sort after: takes the previous millisecond
    assert (uuid7_ms(earlier), earlier > first) == (1_000, True)
    assert uuid7_ms(uuid7_after(1_000, None)) == 1_000


def test_epoch_milliseconds_are_cut_not_rounded_and_survive_float_noise():
    assert epoch_ms(datetime(1970, 1, 1, 0, 0, 1, 999_999, tzinfo=UTC)) == 1_999
    assert from_epoch_seconds(100.123) == from_epoch_ms(100_123)  # 100.123 is 100.12299999... as a float
    assert utc_text(from_epoch_ms(100_123)) == "1970-01-01T00:01:40.123+00:00"


async def test_a_message_time_keeps_its_milliseconds_and_nothing_finer_on_both_dialects(url):
    at = datetime(2026, 11, 21, 9, 30, 15, 123_987, tzinfo=timedelta_zone(2))
    await save(url, [{"role": "user", "content": "hi", "id": new_id(), "created_at": at}])

    (row,) = await rows_of(url, "web:alice")
    assert row.created_at == datetime(2026, 11, 21, 7, 30, 15, 123_000, tzinfo=UTC)  # UTC, cut to the millisecond
    assert row.created_at.tzinfo == UTC


async def test_sqlite_stores_the_time_as_fixed_width_utc_text(url):
    if not url.startswith("sqlite"):
        pytest.skip("Postgres stores a timestamptz")
    for at in (from_epoch_ms(5), from_epoch_ms(1_788_256_800_123)):
        await save(url, [{"role": "user", "content": "hi", "id": new_id(), "created_at": at}])
    async with get_engine(url).connect() as conn:
        texts = (await conn.execute(sa.text("SELECT created_at FROM pincer_session_messages"))).scalars().all()
    assert sorted(texts) == ["1970-01-01T00:00:00.005+00:00", "2026-09-01T10:00:00.123+00:00"]
    assert {len(t) for t in texts} == {29}


async def test_a_naive_time_is_refused(url):
    with pytest.raises(sa.exc.StatementError, match="naive"):
        await save(url, [{"role": "user", "content": "hi", "id": new_id(), "created_at": datetime(2026, 1, 1)}])


def timedelta_zone(hours: int):
    from datetime import timezone

    return timezone(timedelta(hours=hours))


async def save(url: str, inserts: list[dict[str, Any]], *, session_id: str = "web:alice") -> None:
    at = from_epoch_ms(1_000)
    await SessionService(url).save(
        session_id=session_id,
        user_id="alice",
        channel="web",
        metadata="{}",
        created_at=at,
        updated_at=at,
        messages=MessageChanges(insert=inserts),
    )


# ── what a row holds ─────────────────────────────────────────────────


async def test_raw_output_and_tool_calls_come_back_with_their_keys_in_the_order_written(url):
    """`json`, not `jsonb`, on Postgres: a request rebuilt after a reload must be the request sent before
    it, or a prompt cache keyed on that prefix misses (and `jsonb` sorts keys)."""
    call = ToolCall(id="t1", name="lookup", arguments={"zone": "eu", "after": 2, "b": {"y": 1, "x": 2}})
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("look it up"))
    await manager.add_message(session, thinking_reply(1, tool=call))
    before = [json.dumps(m.to_dict()) for m in session.messages]

    again = await reload(url)

    assert [json.dumps(m.to_dict()) for m in again.messages] == before


async def test_a_nul_character_is_stripped_from_text_in_memory_as_in_the_row_and_kept_in_json(url):
    """Postgres text takes no NUL. The message in memory loses it when it is saved, as its row does, so
    the request sent before an eviction and the one rebuilt after it are the same."""
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("a\x00b"))
    reply = thinking_reply(1)
    reply.raw[1]["text"] = "c\x00d"
    await manager.add_message(session, reply)

    again = await reload(url)

    assert session.messages[0].content == again.messages[0].content == "ab"
    assert again.messages[1].raw[1]["text"] == "c\x00d"  # escaped as \u0000 in the JSON, which `json` keeps
    assert [m.to_dict() for m in again.messages] == [m.to_dict() for m in session.messages]


async def test_a_lone_surrogate_is_saved_as_a_question_mark_and_does_not_wedge_the_session(url):
    """Half an emoji (a messenger cut the pair) cannot be encoded as UTF-8: the insert would fail on every
    save while the session stays cached. It becomes `?`, in memory as in the row, text and JSON alike."""
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("cut \ud83d"))
    call = ToolCall(id="t1", name="note", arguments={"text": "half \ude00"})
    reply = thinking_reply(1, tool=call)
    reply.raw[0]["thinking"] = "hm \ud83d"
    await manager.add_message(session, reply)
    await manager.add_message(session, user("next"))  # the session still saves

    again = await reload(url)

    assert [m.content for m in again.messages] == ["cut ?", "", "next"]
    assert again.messages[1].raw[0]["thinking"] == "hm ?"
    assert again.messages[1].tool_calls[0].arguments == {"text": "half ?"}
    assert [m.to_dict() for m in again.messages] == [m.to_dict() for m in session.messages]


async def test_a_compaction_summary_rewritten_under_a_saved_row_is_cleaned_in_memory_too(url):
    """A summary takes a saved row's id (the first message it replaces), so it is an update, not a new
    message: it is still brought to what its row holds before it is written."""
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    for message in (user("one"), thinking_reply(1), user("two")):
        await manager.add_message(session, message)
    summary = LLMMessage(
        role=MessageRole.SYSTEM,
        content="SUM\x00 \ud83d",
        raw=[{"type": "compaction", "id": "cmp_1", "encrypted_content": "s\ud83d"}],
        wire=_OPENAI,
    )
    assert await manager.compact(session, session.messages[:2], summary)

    again = await reload(url)

    assert (session.messages[0].content, session.messages[0].raw[0]["encrypted_content"]) == ("SUM ?", "s?")
    assert [m.to_dict() for m in again.messages] == [m.to_dict() for m in session.messages]


async def test_tool_call_ids_names_and_the_wire_are_cleaned_in_memory_so_the_pair_survives_a_reload(url):
    """`tool_call_id` and `wire` are TEXT (no NUL), the call's id and name sit in JSON: all are cleaned
    alike, in memory as in the rows, so the call and its result still pair after a reload."""
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("go"))
    call = ToolCall(id="id\x00", name="no\x00te\ud83d", arguments={})
    reply = thinking_reply(1, tool=call)
    reply.wire = "w\x00\ud83d"
    await manager.add_message(session, reply)
    await manager.add_message(session, LLMMessage(role=MessageRole.TOOL_RESULT, content="ok", tool_call_id="id\x00"))

    again = await reload(url)

    assert (again.messages[1].tool_calls[0].id, again.messages[2].tool_call_id) == ("id", "id")
    assert (again.messages[1].tool_calls[0].name, again.messages[1].wire) == ("note?", "w?")
    assert [m.to_dict() for m in again.messages] == [m.to_dict() for m in session.messages]
    assert _sanitize_tool_pairs(list(again.messages)) == list(again.messages)


async def test_a_slower_save_finishing_after_a_later_one_does_not_duplicate_rows(url):
    """An eviction saves outside the turn lock. Saves of one session run one after the other, so the
    later one plans from what the earlier one stored."""
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("u0"))
    real = manager._store.save
    gate = asyncio.Event()
    calls: list[None] = []

    async def first_is_slow(**kwargs: Any) -> None:
        calls.append(None)
        if len(calls) == 1:
            await gate.wait()
        await real(**kwargs)

    manager._store.save = first_is_slow  # type: ignore[method-assign]
    session.messages.append(thinking_reply(0))
    slow = asyncio.create_task(manager.save(session))
    await asyncio.sleep(0)
    session.messages.extend([user("u1"), thinking_reply(1)])
    later = asyncio.create_task(manager.save(session))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(slow, later)
    await manager.add_message(session, user("u2"))  # the next save plans from the rows the session owns

    assert [r.content for r in await rows_of(url, "web:alice")] == ["u0", "answer 0", "u1", "answer 1", "u2"]


@pytest.mark.parametrize(
    ("role", "column", "value"),
    [
        ("user", "tool_calls", [{"id": "t", "name": "n", "arguments": {}}]),
        ("assistant", "tool_call_id", "t1"),
        ("tool_result", "raw", [{"type": "text", "text": "x"}]),
        ("assistant", "updated_at", from_epoch_ms(1)),
        ("system", "channel_message_id", "m1"),
        ("assistant", "context", "[memories]"),
        ("assistant", "tool_additions", ["t5"]),
        ("system", "tool_additions", ["t5"]),
        ("bot", None, None),
    ],
)
async def test_the_table_refuses_a_field_the_role_cannot_have(url, role, column, value):
    await save(url, [])
    async with session_scope(url) as session:
        ref = (await SessionRepository(session).get_by(session_id="web:alice")).id
    row = {"id": new_id(), "session_id": ref, "role": role, "content": "", "created_at": from_epoch_ms(2)}
    if column:
        row[column] = value
    with pytest.raises(IntegrityError):
        async with session_scope(url) as session:
            session.add(SessionMessage(**row))


async def test_the_service_drops_a_field_the_role_cannot_have_instead_of_failing_the_save(url, caplog):
    await save(
        url, [{"role": "user", "content": "hi", "tool_call_id": "t1", "id": new_id(), "created_at": from_epoch_ms(1)}]
    )

    (row,) = await rows_of(url, "web:alice")
    assert row.tool_call_id is None
    assert "Not storing tool_call_id on a user message" in caplog.text


async def test_the_service_drops_a_surfaced_tools_record_an_assistant_message_cannot_have(url, caplog):
    await save(
        url,
        [
            {
                "role": "assistant",
                "content": "hi",
                "tool_additions": ["t5"],
                "id": new_id(),
                "created_at": from_epoch_ms(1),
            }
        ],
    )

    (row,) = await rows_of(url, "web:alice")
    assert row.tool_additions is None
    assert "Not storing tool_additions on a assistant message" in caplog.text


# ── the tools a message surfaced (deferred tools, slice 7) ───────────


async def test_the_tools_a_message_surfaced_survive_a_reload_and_an_old_row_has_none(url):
    """A user message and a tool result carry the names of the tools surfaced with them; a row saved
    before the column (no such key) loads with none. Never shown to people as history."""
    call = ToolCall(id="c1", name="lookup", arguments={})
    old = {"role": "user", "content": "from before", "id": new_id(), "created_at": from_epoch_ms(1)}
    await save(url, [old])
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    assert session.messages[0].tool_additions == []  # precondition: the old row loads without a record
    with_record = LLMMessage(role=MessageRole.USER, content="alpha", tool_additions=["t5", "t6"])
    result = LLMMessage(role=MessageRole.TOOL_RESULT, content="ok", tool_call_id="c1", tool_additions=["t9"])
    await manager.add_messages(session, [with_record, thinking_reply(1, tool=call), result, user("plain")])

    again = await reload(url)
    assert [(m.content, m.tool_additions) for m in again.messages if m.role != MessageRole.ASSISTANT] == [
        ("from before", []),
        ("alpha", ["t5", "t6"]),
        ("ok", ["t9"]),
        ("plain", []),
    ]
    page = await SessionService(url).history("web:alice", limit=10)
    assert all("tool_additions" not in message for message in page)


async def test_a_record_set_after_a_message_was_saved_rewrites_its_row(url):
    """The turn's user message is saved before its tools are chosen: the record is set on the saved
    message and the next save writes it."""
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    message = user("alpha")
    await manager.add_message(session, message)
    assert (await reload(url)).messages[0].tool_additions == []  # precondition: saved without a record

    message.tool_additions = ["t5"]
    await manager.save(session)

    assert (await reload(url)).messages[0].tool_additions == ["t5"]


# ── order, and the latest raw output ─────────────────────────────────


async def test_the_history_comes_back_in_order_with_messages_saved_in_one_millisecond(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    calls = [ToolCall(id=f"t{n}", name="lookup", arguments={"n": n}) for n in range(5)]
    await manager.add_message(session, user("go"))
    await manager.add_message(session, LLMMessage(role=MessageRole.ASSISTANT, content="", tool_calls=calls))
    results = [LLMMessage(role=MessageRole.TOOL_RESULT, content=f"r{n}", tool_call_id=f"t{n}") for n in range(5)]
    await manager.add_messages(session, results)  # one save, one instant

    again = await reload(url)

    assert [m.to_dict() for m in again.messages] == [m.to_dict() for m in session.messages]
    times = [m.stored.created_at for m in again.messages]
    assert times == sorted(times)


async def test_the_latest_raw_output_and_window_are_still_the_latest_after_a_reload(url):
    """Every request replays each assistant message's raw output while its wire matches, and only the
    last compaction window; both are found by position. Rows ordered by time keep those positions."""
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    for message in (
        window(1),
        user("one"),
        thinking_reply(1),
        window(2),
        user("two"),
        thinking_reply(2),
        user("three"),
    ):
        await manager.add_message(session, message)

    again = await reload(url)

    assert last_window_index(again.messages, _OPENAI) == last_window_index(session.messages, _OPENAI) == 3
    replayed = [replayable_raw(m, _WIRE) for m in again.messages if m.role is MessageRole.ASSISTANT]
    assert replayed == [replayable_raw(m, _WIRE) for m in session.messages if m.role is MessageRole.ASSISTANT]
    latest = next(m for m in reversed(again.messages) if m.raw and m.role is MessageRole.ASSISTANT)
    assert latest.raw[0]["signature"] == "SIG2"


async def test_a_reloaded_history_appends_after_its_last_message(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("one"))
    await manager.add_message(session, thinking_reply(1))

    later = manager_on(url)
    again = await later.get_or_create("alice", "web")
    await later.add_message(again, user("two"))
    await later.add_message(again, thinking_reply(2))

    final = await reload(url)
    assert [m.content for m in final.messages] == ["one", "answer 1", "two", "answer 2"]


# ── saves write only what changed ────────────────────────────────────


async def test_a_turn_inserts_only_its_new_messages(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("one"))
    saves = spy_saves(manager)

    await manager.add_message(session, thinking_reply(1))
    await manager.add_messages(session, [user("two"), thinking_reply(2)])
    await manager.save(session)  # nothing changed in between

    assert [(len(s.insert), len(s.update), len(s.delete)) for s in saves] == [(1, 0, 0), (2, 0, 0), (0, 0, 0)]


async def test_a_save_retried_after_one_that_landed_but_failed_adds_nothing_twice(url):
    """The JSON list was overwritten whole, so a retried save was harmless. Rows are inserted: a save
    whose commit went through but whose caller saw an error (a dropped connection) is retried with the
    same rows, which overwrite themselves."""
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("one"))
    real = manager._store.save
    failures: list[None] = []

    async def lands_then_fails(**kwargs: Any) -> None:
        await real(**kwargs)
        if not failures:
            failures.append(None)
            raise OSError("connection lost after the commit")

    manager._store.save = lands_then_fails  # type: ignore[method-assign]
    with pytest.raises(OSError):
        await manager.add_messages(session, [thinking_reply(1), user("two")])
    await manager.save(session)

    assert [r.content for r in await rows_of(url, "web:alice")] == ["one", "answer 1", "two"]
    assert [m.content for m in (await reload(url)).messages] == ["one", "answer 1", "two"]


async def test_an_unchanged_session_is_not_written_when_evicted(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("one"))
    saves = spy_saves(manager)

    await manager.evict("web:alice")

    assert saves == []


async def test_a_pair_repair_rewrites_the_message_it_rebuilt_in_place(url):
    """The repaired message keeps its row and time: it stays where it was, not after the reply."""
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    calls = [ToolCall(id="ta", name="a", arguments={}), ToolCall(id="tb", name="b", arguments={})]
    await manager.add_message(session, user("go"))
    await manager.add_message(session, LLMMessage(role=MessageRole.ASSISTANT, content="calling", tool_calls=calls))
    await manager.add_message(session, LLMMessage(role=MessageRole.TOOL_RESULT, content="a done", tool_call_id="ta"))
    await manager.add_message(session, user("and?"))
    rebuilt_row = session.messages[1].stored.id
    saves = spy_saves(manager)

    session.messages = _sanitize_tool_pairs(session.messages)  # `tb` was never answered
    await manager.save(session)

    ((changes),) = saves
    assert ([r["id"] for r in changes.update], changes.insert, changes.delete) == ([rebuilt_row], [], [])
    again = await reload(url)
    assert [(m.role, m.content) for m in again.messages] == [
        (MessageRole.USER, "go"),
        (MessageRole.ASSISTANT, "calling"),
        (MessageRole.TOOL_RESULT, "a done"),
        (MessageRole.USER, "and?"),
    ]
    assert [c.id for c in again.messages[1].tool_calls] == ["ta"]


async def test_a_compaction_summary_takes_the_time_of_the_first_message_it_replaces_and_retires_them(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    for message in (user("one"), thinking_reply(1), user("two"), thinking_reply(2), user("three")):
        await manager.add_message(session, message)
    prefix = session.messages[:4]
    first_at = prefix[0].stored.created_at
    saves = spy_saves(manager)

    summary = LLMMessage(role=MessageRole.SYSTEM, content="[Previous conversation summary]\nearlier")
    assert await manager.compact(session, prefix, summary)

    ((changes),) = saves
    assert ([r["role"] for r in changes.insert], changes.update, changes.delete) == (["system"], [], [])
    assert sorted(changes.retire) == sorted(m.stored.id for m in prefix)
    again = await reload(url)
    assert [(m.role, m.content) for m in again.messages] == [
        (MessageRole.SYSTEM, summary.content),
        (MessageRole.USER, "three"),
    ]
    assert again.messages[0].stored.created_at == first_at
    # Nothing it replaced is lost: the rows are retired, the user's words as they were
    every = await all_rows_of(url, "web:alice")
    assert sorted((r.content, r.retired_at is not None) for r in every) == sorted(
        [
            ("one", True),
            ("answer 1", True),
            ("two", True),
            ("answer 2", True),
            (summary.content, False),
            ("three", False),
        ]
    )


async def test_a_message_put_before_stored_ones_moves_them_after_it(url):
    """No code path does this today; if one did, the order would still be the list's."""
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("one"))
    await manager.add_message(session, user("three"))

    session.messages.insert(1, user("two"))
    await manager.save(session)

    again = await reload(url)
    assert [m.content for m in again.messages] == ["one", "two", "three"]


async def test_a_message_put_at_the_head_goes_a_millisecond_before_the_first_and_moves_nothing(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("one"))
    first = session.messages[0].stored
    saves = spy_saves(manager)

    session.messages.insert(0, user("zero"))
    await manager.save(session)

    ((changes),) = saves
    assert (len(changes.insert), changes.update, changes.delete) == (1, [], [])
    assert changes.insert[0]["created_at"] == first.created_at - timedelta(milliseconds=1)
    again = await reload(url)
    assert [m.content for m in again.messages] == ["zero", "one"]


async def test_a_stored_message_that_has_to_move_keeps_its_own_time(url):
    """Room cannot always be made: here a message goes between two stored in the same millisecond, and
    the second has to move after it. It keeps its millisecond rather than jumping to now."""
    at = from_epoch_ms(1_000_000)
    # Same millisecond, same counter: they differ only in their random tail
    first, second = sorted({uuid7_at(1_000_000, 5) for _ in range(2)} | {uuid7_at(1_000_000, 5)})[:2]
    await save(
        url,
        [
            {"role": "user", "content": "one", "id": first, "created_at": at},
            {"role": "user", "content": "three", "id": second, "created_at": at},
        ],
    )
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")

    session.messages.insert(1, user("two"))  # its id gets counter 6: after both
    await manager.save(session)

    rows = await rows_of(url, "web:alice")
    assert [(r.content, r.created_at) for r in rows] == [("one", at), ("two", at), ("three", at)]


async def test_a_move_retried_after_a_failed_save_deletes_the_old_row_and_retires_nothing(url):
    """The failed save already gave the moved message its new row, so the retry's walk sees no move: the
    old row is still deleted (the message lives on in the new one), not retired and shown twice."""
    at = from_epoch_ms(1_000_000)
    first, second = sorted({uuid7_at(1_000_000, 5) for _ in range(2)} | {uuid7_at(1_000_000, 5)})[:2]
    await save(
        url,
        [
            {"role": "user", "content": "one", "id": first, "created_at": at},
            {"role": "user", "content": "three", "id": second, "created_at": at},
        ],
    )
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    real = manager._store.save

    async def fails(**kwargs: Any) -> None:
        raise OSError("connection lost before the commit")

    manager._store.save = fails  # type: ignore[method-assign]
    session.messages.insert(1, user("two"))  # "three" has to move after it
    with pytest.raises(OSError):
        await manager.save(session)
    manager._store.save = real  # type: ignore[method-assign]
    saves = spy_saves(manager)
    await manager.save(session)

    ((changes),) = saves
    assert (list(changes.delete), list(changes.retire)) == ([second], [])
    every = await all_rows_of(url, "web:alice")
    assert [(r.content, r.retired_at) for r in every] == [("one", None), ("two", None), ("three", None)]


@pytest.mark.parametrize("landed", [False, True], ids=["failed-before-commit", "landed-then-failed"])
async def test_a_message_whose_move_failed_and_that_then_leaves_the_history_stays_in_it_once(url, landed):
    """A failed save moved "three" to a new row; it is cut before the retry. Both rows are retired, not
    deleted: the failed save wrote the new one and deleted the old one, or did neither, so exactly one of
    them holds it."""
    at = from_epoch_ms(1_000_000)
    first, second = sorted({uuid7_at(1_000_000, 5) for _ in range(2)} | {uuid7_at(1_000_000, 5)})[:2]
    await save(
        url,
        [
            {"role": "user", "content": "one", "id": first, "created_at": at},
            {"role": "user", "content": "three", "id": second, "created_at": at},
        ],
    )
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    real = manager._store.save

    async def fails(**kwargs: Any) -> None:
        if landed:
            await real(**kwargs)
        raise OSError("connection lost")

    manager._store.save = fails  # type: ignore[method-assign]
    session.messages.insert(1, user("two"))  # "three" has to move after it
    with pytest.raises(OSError):
        await manager.save(session)
    moved_to = session.messages[2].stored.id
    manager._store.save = real  # type: ignore[method-assign]
    del session.messages[2]  # cut before the retry
    saves = spy_saves(manager)
    await manager.save(session)

    ((changes),) = saves
    assert (list(changes.delete), sorted(changes.retire)) == ([], sorted([second, moved_to]))
    every = await all_rows_of(url, "web:alice")
    # Where "three" sorts depends on which of its rows held it; it is there once, retired
    assert sorted((r.content, r.retired_at is not None) for r in every) == [
        ("one", False),
        ("three", True),
        ("two", False),
    ]


async def test_an_emergency_cut_retires_only_the_rows_it_drops_and_keeps_the_summaries(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    summary = LLMMessage(role=MessageRole.SYSTEM, content="[Previous conversation summary]\nolder")
    for message in (summary, user("one"), thinking_reply(1), user("two"), thinking_reply(2)):
        await manager.add_message(session, message)
    prefix = session.messages[:3]
    saves = spy_saves(manager)

    assert await manager.cut(session, prefix, keep=[summary])

    ((changes),) = saves
    assert (changes.insert, changes.update, changes.delete) == ([], [], [])
    assert sorted(changes.retire) == sorted(m.stored.id for m in prefix[1:])
    again = await reload(url)
    assert [m.content for m in again.messages] == [summary.content, "two", "answer 2"]
    assert again.messages[0].stored == summary.stored  # the summary kept its row
    every = await all_rows_of(url, "web:alice")
    assert [(r.content, r.retired_at is not None) for r in every] == [
        (summary.content, False),
        ("one", True),
        ("answer 1", True),
        ("two", False),
        ("answer 2", False),
    ]


async def test_a_message_dropped_after_a_save_that_landed_but_failed_is_retired(url):
    """The failed save's rows went in; the history then lost those messages (a clear). The next save
    retires them too, rather than leaving live rows nothing holds that would come back on a reload."""
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("kept"))
    real = manager._store.save
    failures: list[None] = []

    async def lands_then_fails(**kwargs: Any) -> None:
        await real(**kwargs)
        if not failures:
            failures.append(None)
            raise OSError("connection lost after the commit")

    manager._store.save = lands_then_fails  # type: ignore[method-assign]
    with pytest.raises(OSError):
        await manager.add_message(session, user("dropped"))
    session.messages = session.messages[:1]
    await manager.save(session)

    assert [r.content for r in await rows_of(url, "web:alice")] == ["kept"]
    assert [(r.content, r.retired_at is not None) for r in await all_rows_of(url, "web:alice")] == [
        ("kept", False),
        ("dropped", True),
    ]


async def test_a_raw_output_is_hashed_once_not_on_every_save(url, monkeypatch):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    reply = thinking_reply(1)
    await manager.add_message(session, reply)
    assert reply.raw_hash is not None
    dumped: list[Any] = []
    real_dumps = json.dumps

    def counting(value: Any, *args: Any, **kwargs: Any) -> str:
        if value is reply.raw:
            dumped.append(value)
        return real_dumps(value, *args, **kwargs)

    monkeypatch.setattr("pincer.core.session.json.dumps", counting)
    await manager.add_message(session, user("next"))

    assert dumped == []


async def test_an_edit_through_the_manager_rewrites_the_message_and_the_next_turn_reads_it(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("helo"))
    async with session_scope(url) as db:
        await db.exec(
            sa.update(SessionMessage)
            .where(SessionMessage.id == session.messages[0].stored.id)
            .values(channel_message_id="tg-42")
        )
    session.metadata["seen"] = "true"  # an unsaved change of the cached copy

    assert await manager.edit_message("web:alice", "tg-42", "hel\x00lo \ud83d") is True
    assert await manager.edit_message("web:alice", "tg-43", "nope") is False

    again = await manager.get_or_create("alice", "web")
    assert again is not session  # the stale copy is gone
    assert (again.messages[0].content, again.metadata) == ("hello ?", {"seen": "true"})
    (row,) = await rows_of(url, "web:alice")
    assert row.updated_at is not None


def migration_0035() -> Any:
    import importlib.util

    path = Path(__file__).resolve().parents[2] / "src/pincer/db/migrations/versions/0035_session_messages.py"
    spec = importlib.util.spec_from_file_location("migration_0035", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def migration_0039() -> Any:
    import importlib.util

    path = Path(__file__).resolve().parents[2] / "src/pincer/db/migrations/versions/0039_message_tool_additions.py"
    spec = importlib.util.spec_from_file_location("migration_0039", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_the_migrations_hold_the_same_role_fields_as_the_model():
    """0035 created the table with its frozen map; 0039 added a column, with its own frozen roles."""
    from pincer.models.sessions import ROLE_FIELDS

    added = migration_0039()
    assert {**migration_0035().ROLE_FIELDS, added.COLUMN: added.ROLES} == ROLE_FIELDS


def test_migrated_histories_joined_by_time_keep_every_tool_pair():
    """0035 makes the times up, spread over each session's life. Two sessions that lived at the same
    time interleave by those times when an identity merge joins them (`SessionMessageRepository.move`):
    each tool group shares one millisecond, so no message of the other lands between a call and its
    result, and the agent's repair drops nothing."""
    module = migration_0035()

    def history(name: str) -> list[dict[str, Any]]:
        turns: list[dict[str, Any]] = []
        for n in range(6):
            call = {"id": f"{name}{n}", "name": "lookup", "arguments": {}}
            turns += [
                {"role": "user", "content": f"{name} asks {n}"},
                {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool_result", "content": "ok", "tool_call_id": call["id"]},
                {"role": "assistant", "content": f"{name} answer {n}"},
            ]
        return turns

    rows = [
        *module._rows_of(new_id(), json.dumps(history("a")), 1_000_000, 1_090_000),
        *module._rows_of(new_id(), json.dumps(history("b")), 1_000_001, 1_090_001),
    ]
    rows.sort(key=lambda row: (row["created_at"], row["id"]))
    joined = [
        LLMMessage.from_dict({k: v for k, v in row.items() if v is not None and k not in ("id", "session_id")})
        for row in rows
    ]

    assert [m.role for m in joined].count(MessageRole.TOOL_RESULT) == 12
    assert _sanitize_tool_pairs(joined) == joined
    # The group's messages share a millisecond, the ids keeping their order
    a_call = next(i for i, m in enumerate(joined) if m.tool_calls and m.tool_calls[0].id == "a0")
    assert joined[a_call + 1].tool_call_id == "a0"
    assert rows[a_call]["created_at"] == rows[a_call + 1]["created_at"]


async def test_clearing_deletes_every_message_row(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    await manager.add_message(session, user("one"))
    await manager.add_message(session, thinking_reply(1))

    await manager.clear(session)

    assert await rows_of(url, "web:alice") == []


async def test_a_session_read_from_its_old_key_stores_its_messages_anew_at_their_own_times(url):
    old = manager_on(url)
    legacy = await old.get_or_create("alice", "telegram")
    await old.add_message(legacy, user("before identities"))
    said_at = legacy.messages[0].stored.created_at

    manager = manager_on(url)
    session = await manager.get_or_create("alice", "telegram", pincer_user_id="usr_a")
    assert session.session_id == "unified:usr_a"
    await manager.add_message(session, user("after"))

    unified = await rows_of(url, "unified:usr_a")
    assert [(r.content, r.created_at == said_at) for r in unified] == [("before identities", True), ("after", False)]
    assert [r.content for r in await rows_of(url, "telegram:alice")] == ["before identities"]  # left as it was


# ── what people see, and edits ───────────────────────────────────────


async def test_a_history_page_leaves_out_context_and_raw_and_pages_back_by_time(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    for n in range(5):
        message = user(f"u{n}")
        message.context = "[memories]"
        await manager.add_message(session, message)
    service = SessionService(url)

    newest = await service.history("web:alice", limit=2)
    older = await service.history("web:alice", limit=2, before=(newest[0]["created_at"], newest[0]["id"]))

    assert [m["content"] for m in newest] == ["u3", "u4"]
    assert [m["content"] for m in older] == ["u1", "u2"]
    assert set(newest[0]) == {"id", "role", "content", "is_error", "tool_calls", "images", "created_at", "updated_at"}
    assert await service.history("web:nobody", limit=2) == []


async def test_an_edit_rewrites_the_user_message_the_messenger_names_and_stamps_it(url):
    ref_message = {"role": "user", "content": "helo", "id": new_id(), "created_at": from_epoch_ms(1)}
    await save(url, [ref_message])
    edited_at = from_epoch_ms(9_000)
    async with session_scope(url) as session:
        ref = (await SessionRepository(session).get_by(session_id="web:alice")).id
        await session.exec(
            sa.update(SessionMessage).where(SessionMessage.id == ref_message["id"]).values(channel_message_id="tg-42")
        )
        repo = SessionMessageRepository(session)
        assert await repo.edit(ref, "tg-42", "hello", at=edited_at) is True
        assert await repo.edit(ref, "tg-43", "nope", at=edited_at) is False

    (row,) = await rows_of(url, "web:alice")
    assert (row.content, row.updated_at, row.created_at) == ("hello", edited_at, from_epoch_ms(1))


# ── retired rows (issue #243) ────────────────────────────────────────


async def test_a_clear_retires_every_row_on_any_channel_and_the_model_loads_none(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "telegram")
    for message in (user("one"), thinking_reply(1)):
        await manager.add_message(session, message)

    await manager.clear(session)

    assert (await reload(url, channel="telegram")).messages == []
    every = await all_rows_of(url, "telegram:alice")
    assert [(r.content, r.retired_at is not None) for r in every] == [("one", True), ("answer 1", True)]


async def test_a_message_that_moves_to_a_new_row_loses_the_old_one_and_is_not_duplicated(url):
    at = from_epoch_ms(1_000_000)
    first, second = sorted({uuid7_at(1_000_000, 5) for _ in range(2)} | {uuid7_at(1_000_000, 5)})[:2]
    await save(
        url,
        [
            {"role": "user", "content": "one", "id": first, "created_at": at},
            {"role": "user", "content": "three", "id": second, "created_at": at},
        ],
    )
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    saves = spy_saves(manager)

    session.messages.insert(1, user("two"))  # "three" has to move after it
    await manager.save(session)

    ((changes),) = saves
    assert (changes.delete, changes.retire) == ([second], [])
    every = await all_rows_of(url, "web:alice")
    assert [(r.content, r.retired_at) for r in every] == [("one", None), ("two", None), ("three", None)]


async def test_an_edit_reaches_only_a_live_message(url):
    ref_message = {"role": "user", "content": "helo", "id": new_id(), "created_at": from_epoch_ms(1)}
    await save(url, [ref_message])
    async with session_scope(url) as session:
        ref = (await SessionRepository(session).get_by(session_id="web:alice")).id
        await session.exec(
            sa.update(SessionMessage)
            .where(SessionMessage.id == ref_message["id"])
            .values(channel_message_id="tg-42", retired_at=from_epoch_ms(5))
        )
        assert await SessionMessageRepository(session).edit(ref, "tg-42", "hello", at=from_epoch_ms(9)) is False

    (row,) = await all_rows_of(url, "web:alice")
    assert (row.content, row.updated_at) == ("helo", None)


async def test_a_transcript_page_keeps_retired_rows_and_leaves_out_what_was_not_said(url):
    manager = manager_on(url)
    session = await manager.get_or_create("alice", "web")
    call = ToolCall(id="t1", name="lookup", arguments={})
    for message in (
        user("one"),
        thinking_reply(1, tool=call),
        LLMMessage(role=MessageRole.TOOL_RESULT, content="found", tool_call_id="t1"),
        thinking_reply(2),
        user("two"),
    ):
        await manager.add_message(session, message)
    summary = LLMMessage(role=MessageRole.SYSTEM, content="[Previous conversation summary]")
    assert await manager.compact(session, list(session.messages[:4]), summary)
    cut_short = LLMMessage(role=MessageRole.ASSISTANT, content="half a", is_error=True)
    await manager.add_message(session, cut_short)
    service = SessionService(url)

    shown = await service.transcript("web:alice", limit=10)
    newest = await service.transcript("web:alice", limit=2)
    older = await service.transcript("web:alice", limit=2, before=(newest[0]["created_at"], newest[0]["id"]))

    assert [(m["role"], m["content"], m["is_error"]) for m in shown] == [
        ("user", "one", False),
        ("assistant", "answer 2", False),
        ("user", "two", False),
        ("assistant", "half a", True),
    ]
    assert [m["content"] for m in older + newest] == ["one", "answer 2", "two", "half a"]
    # The model's history is the summary and what followed it
    assert [m["content"] for m in await service.history("web:alice", limit=10)] == [
        summary.content,
        "two",
        "half a",
    ]


async def test_a_web_conversation_s_session_records_its_id_and_no_other_session_does(url):
    manager = manager_on(url)
    for user_id, key in (("alice", f"web:alice:{_CONVERSATION}"), ("alice", None), ("bob", "telegram:bob")):
        session = await manager.get_or_create(user_id, "web", session_key=key)
        await manager.add_message(session, user("hi"))

    async with session_scope(url) as session:
        rows = (await session.exec(sa.select(ChatSession.session_id, ChatSession.conversation_id))).all()
        owner = await SessionRepository(session).owner_of(_CONVERSATION)
    assert {key: (str(c) if c else None) for key, c in rows} == {
        f"web:alice:{_CONVERSATION}": _CONVERSATION,
        "web:alice": None,
        "telegram:bob": None,
    }
    assert owner == f"web:alice:{_CONVERSATION}"


async def test_the_session_created_first_owns_a_conversation_another_identity_also_names(url):
    """A second identity that raced the owner's first turn still saves (its turn never fails), but it is
    not the owner, and its session is not listed as a conversation of its own."""
    manager = manager_on(url)
    mine = await manager.get_or_create("alice", "web", session_key=f"web:alice:{_CONVERSATION}")
    await manager.add_message(mine, user("mine"))
    theirs = await manager.get_or_create("bob", "web", session_key=f"web:bob:{_CONVERSATION}")
    await manager.add_message(theirs, user("theirs"))

    service = SessionService(url)
    assert await service.conversation_owner(_CONVERSATION) == f"web:alice:{_CONVERSATION}"
    assert [c["conversation_id"] for c in await service.conversations("alice", "web", limit=5)] == [_CONVERSATION]
    assert await service.conversations("bob", "web", limit=5) == []


async def test_a_rename_re_keys_a_conversation_and_keeps_its_id(url):
    manager = manager_on(url)
    session = await manager.get_or_create("usr_hash", "web", session_key=f"web:usr_hash:{_CONVERSATION}")
    await manager.add_message(session, user("hi"))

    async with session_scope(url) as db:
        await SessionRepository(db).move_user("usr_hash", "alice")
    async with session_scope(url) as db:
        owner = await SessionRepository(db).owner_of(_CONVERSATION)

    assert owner == f"web:alice:{_CONVERSATION}"
