"""History compaction by prompt tokens (issue #357 slice 9, owner ruling Q20)."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import warnings
from contextlib import aclosing
from typing import Any

import httpx2
import pytest
from anthropic_sse import ScriptedAnthropic, text
from openai_wire import serve_openai
from pydantic import SecretStr

from pincer.core.agent import Agent, StreamEventType, _sanitize_tool_pairs
from pincer.core.compaction import (
    BLANK_REPLY_PROMPT,
    CompactionOutcome,
    Compactor,
    LastRequest,
    choose_cut,
    choose_halving_cut,
    choose_hard_cut,
)
from pincer.llm.base import ImageContent, LLMMessage, LLMResponse, MessageRole, ToolCall
from pincer.llm.openai_common import OpenAICompatibleProvider
from pincer.tools.registry import ToolRegistry

_BIG = 40_000  # characters per earlier message
_SUMMARY = "SUMMARY-OF-THE-EARLIER-TALK"


def _earlier(index: int) -> str:
    head = f"message {index} "
    return head + "x" * (_BIG - len(head))


async def _seed(session_manager, user_id: str, channel: str, count: int = 10) -> None:
    """`count` earlier messages of 40,000 characters, alternating, user first."""
    session = await session_manager.get_or_create(user_id, channel)
    for index in range(count):
        role = MessageRole.USER if index % 2 == 0 else MessageRole.ASSISTANT
        await session_manager.add_message(session, LLMMessage(role=role, content=_earlier(index)))


def _reply(content: str, reads: int) -> tuple[list[dict[str, Any]], str, dict[str, int]]:
    """A text reply whose request reports `reads` cache-read tokens (plus 10 uncached)."""
    return [text(content)], "end_turn", {"cache_read_input_tokens": reads}


def _compactor(summary_llm, cost_tracker, session_manager, memory=None, **overrides: Any) -> Compactor:
    options: dict[str, Any] = {
        "provider": "anthropic",
        "is_free": False,
        "at_tokens": 80_000,
        "to_tokens": 50_000,
    }
    options.update(overrides)
    return Compactor(summary_llm, None, cost_tracker, session_manager, memory, **options)


async def test_a_turn_over_the_limit_compacts_the_oldest_messages_into_a_summary(
    settings, session_manager, cost_tracker
):
    await _seed(session_manager, "user1", "test")
    turns = [_reply("Reply 1", 70_000), _reply("Reply 2", 100_000)]
    async with (
        ScriptedAnthropic(settings, turns) as llm,
        ScriptedAnthropic(settings, [([text(_SUMMARY)], "end_turn")]) as summary_llm,
    ):
        compactor = _compactor(summary_llm.provider, cost_tracker, session_manager)
        agent = Agent(settings, llm.provider, session_manager, cost_tracker, ToolRegistry(), compactor=compactor)
        await agent.handle_message("user1", "test", "turn 1", memory=False)
        await agent.wait_compactions()
        session = await session_manager.get_or_create("user1", "test")
        assert len(session.messages) == 12  # 70K is under the limit: nothing changed
        assert summary_llm.requests == []

        await agent.handle_message("user1", "test", "turn 2", memory=False)
        await agent.wait_compactions()

    assert len(session.messages) == 9
    assert session.messages[0].role == MessageRole.SYSTEM
    assert session.messages[0].content == f"[Previous conversation summary]\n{_SUMMARY}"
    assert session.messages[1].role == MessageRole.USER
    assert session.messages[1].content.startswith("message 6 ")
    assert [m.content for m in session.messages[-4:]] == ["turn 1", "Reply 1", "turn 2", "Reply 2"]
    stored = await session_manager._store.load("test:user1", user_id="user1", channel="test", legacy_fallback=False)
    assert stored is not None
    assert len(stored["messages"]) == 9


async def _compacted_session(settings, session_manager, cost_tracker, agent_llm, summary_llm) -> Agent:
    """Two turns over 10 big earlier messages; the second (100K) compacts them to the summary + message 6 on."""
    await _seed(session_manager, "user1", "test")
    compactor = _compactor(summary_llm.provider, cost_tracker, session_manager)
    agent = Agent(settings, agent_llm.provider, session_manager, cost_tracker, ToolRegistry(), compactor=compactor)
    for turn in ("turn 1", "turn 2"):
        await agent.handle_message("user1", "test", turn, memory=False)
        await agent.wait_compactions()
    return agent


async def test_claude_receives_the_summary_as_a_message_unchanged_until_the_next_compaction(
    settings, session_manager, cost_tracker
):
    turns = [_reply("Reply 1", 70_000), _reply("Reply 2", 100_000), _reply("Reply 3", 1), _reply("Reply 4", 1)]
    async with (
        ScriptedAnthropic(settings, turns) as llm,
        ScriptedAnthropic(settings, [([text(_SUMMARY)], "end_turn")]) as summary_llm,
    ):
        agent = await _compacted_session(settings, session_manager, cost_tracker, llm, summary_llm)
        await agent.handle_message("user1", "test", "turn 3", memory=False)
        await agent.handle_message("user1", "test", "turn 4", memory=False)

    first = llm.requests[2]["messages"][0]
    assert first == {
        "role": "user",
        "content": [
            {"type": "text", "text": f"[Previous conversation summary]\n{_SUMMARY}"},
            {"type": "text", "text": _earlier(6)},
        ],
    }
    assert llm.requests[3]["messages"][0] == first
    assert _SUMMARY not in str(llm.requests[2].get("system"))


class _ScriptedOpenAI:
    """An OpenAI provider whose completions are scripted: (text, prompt_tokens, cached_tokens) each."""

    def __init__(self, settings, replies: list[tuple[str, int, int]]) -> None:
        self._replies = list(replies)
        self.requests: list[dict[str, Any]] = []
        self.provider = OpenAICompatibleProvider(
            settings.model_copy(
                update={
                    "openai_model": "gpt-4o",
                    "openai_api_key": SecretStr("sk-test"),
                    "responses_api_providers": [],  # this test is about Chat Completions
                }
            ),
            "openai",
        )
        serve_openai(self.provider, self._handle)

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        content, prompt, cached = self._replies.pop(0)
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-4o",
                "choices": [
                    {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}
                ],
                "usage": {
                    "prompt_tokens": prompt,
                    "completion_tokens": 5,
                    "total_tokens": prompt + 5,
                    "prompt_tokens_details": {"cached_tokens": cached},
                },
            },
        )


async def test_openai_receives_the_summary_as_a_system_message_after_the_system_prompt(
    settings, session_manager, cost_tracker
):
    await _seed(session_manager, "user1", "test")
    llm = _ScriptedOpenAI(settings, [("Reply 1", 70_010, 70_000), ("Reply 2", 100_010, 100_000), ("Reply 3", 10, 0)])
    async with ScriptedAnthropic(settings, [([text(_SUMMARY)], "end_turn")]) as summary_llm:
        compactor = _compactor(summary_llm.provider, cost_tracker, session_manager)
        agent = Agent(settings, llm.provider, session_manager, cost_tracker, ToolRegistry(), compactor=compactor)
        for turn in ("turn 1", "turn 2", "turn 3"):
            await agent.handle_message("user1", "test", turn, memory=False)
            await agent.wait_compactions()
    await llm.provider.close()

    sent = llm.requests[2]["messages"]
    assert sent[0]["role"] == "system"
    assert _SUMMARY not in sent[0]["content"]
    assert sent[1] == {"role": "system", "content": f"[Previous conversation summary]\n{_SUMMARY}"}
    assert sent[2] == {"role": "user", "content": _earlier(6)}


async def test_under_or_at_the_limit_the_history_is_never_changed_between_turns(
    settings, session_manager, cost_tracker
):
    await _seed(session_manager, "user1", "test")
    # 10 uncached + 79,990 read = exactly 80,000: not over the limit
    turns = [_reply(f"Reply {n}", 79_990) for n in range(1, 4)]
    async with (
        ScriptedAnthropic(settings, turns) as llm,
        ScriptedAnthropic(settings, []) as summary_llm,
    ):
        compactor = _compactor(summary_llm.provider, cost_tracker, session_manager)
        agent = Agent(settings, llm.provider, session_manager, cost_tracker, ToolRegistry(), compactor=compactor)
        for n in range(1, 4):
            await agent.handle_message("user1", "test", f"turn {n}", memory=False)
            await agent.wait_compactions()

    assert summary_llm.requests == []
    for earlier, later in zip(llm.requests, llm.requests[1:], strict=False):
        assert later["messages"][: len(earlier["messages"])] == earlier["messages"]
    session = await session_manager.get_or_create("user1", "test")
    assert len(session.messages) == 16


def _sized(role: MessageRole, **kwargs: Any) -> LLMMessage:
    return LLMMessage(role=role, content="y" * 1000, **kwargs)


async def test_no_cut_treats_the_prompt_for_a_blank_reply_as_the_start_of_a_turn(session_manager):
    """It stands inside the turn: a cut that kept only what follows would drop the user's request and its results."""
    session = await session_manager.get_or_create("user1", "chat")
    call = ToolCall(id="a", name="search", arguments={})
    for message in [
        _sized(MessageRole.USER),
        _sized(MessageRole.ASSISTANT),
        _sized(MessageRole.USER),  # 2: the current turn
        _sized(MessageRole.ASSISTANT, tool_calls=[call]),
        _sized(MessageRole.TOOL_RESULT, tool_call_id="a"),
        LLMMessage(role=MessageRole.USER, context=BLANK_REPLY_PROMPT),
        _sized(MessageRole.ASSISTANT),
    ]:
        await session_manager.add_message(session, message)
    session_manager._cache.clear()  # read back as stored
    messages = (await session_manager.get_or_create("user1", "chat")).messages
    last = LastRequest.measure(8_000, messages, overhead_chars=0)

    assert choose_cut(messages, last, target_tokens=1) == 2
    assert choose_hard_cut(messages, last, target_tokens=1) == 2
    assert choose_halving_cut(messages) == 2


@pytest.mark.parametrize("fields", [{"context": "It is Monday."}, {"images": [ImageContent("eA==", "image/png")]}])
def test_a_message_without_words_still_starts_a_turn(fields):
    messages = [_sized(MessageRole.USER), _sized(MessageRole.ASSISTANT), LLMMessage(role=MessageRole.USER, **fields)]
    assert choose_halving_cut(messages) == 2


def test_a_cut_that_lands_inside_a_tool_pair_moves_past_its_results():
    calls = [ToolCall(id="a", name="search", arguments={}), ToolCall(id="b", name="search", arguments={})]
    messages = [
        _sized(MessageRole.USER),
        _sized(MessageRole.ASSISTANT, tool_calls=calls),
        _sized(MessageRole.TOOL_RESULT, tool_call_id="a"),
        _sized(MessageRole.TOOL_RESULT, tool_call_id="b"),
        _sized(MessageRole.ASSISTANT),
        _sized(MessageRole.USER),
        _sized(MessageRole.ASSISTANT),
        _sized(MessageRole.USER),
    ]
    last = LastRequest.measure(8_000, messages, overhead_chars=0)
    # About 1,500 tokens must go: the oldest two messages, which would end the cut on a tool result
    cut = choose_cut(messages, last, target_tokens=8_000 + 2048 - 1_500)

    assert cut == 4
    assert messages[cut].role == MessageRole.ASSISTANT and not messages[cut].tool_calls
    assert _sanitize_tool_pairs(messages[cut:]) == messages[cut:]
    assert _sanitize_tool_pairs(messages[:cut]) == messages[:cut]  # the pair goes whole


@pytest.mark.parametrize(("reads", "compacted"), [(40_001, True), (0, False)])
async def test_the_trigger_counts_cache_writes_and_reads(settings, session_manager, cost_tracker, reads, compacted):
    await _seed(session_manager, "user1", "test")
    usage = {"cache_creation_input_tokens": 40_000, "cache_read_input_tokens": reads}  # + 10 uncached
    async with (
        ScriptedAnthropic(settings, [([text("Reply 1")], "end_turn", usage)]) as llm,
        ScriptedAnthropic(settings, [([text(_SUMMARY)], "end_turn")]) as summary_llm,
    ):
        compactor = _compactor(summary_llm.provider, cost_tracker, session_manager)
        agent = Agent(settings, llm.provider, session_manager, cost_tracker, ToolRegistry(), compactor=compactor)
        await agent.handle_message("user1", "test", "turn 1", memory=False)
        await agent.wait_compactions()

    session = await session_manager.get_or_create("user1", "test")
    assert (session.messages[0].role == MessageRole.SYSTEM) is compacted
    assert len(summary_llm.requests) == (1 if compacted else 0)


async def test_the_summary_call_is_recorded_in_the_cost_log(settings, session_manager, cost_tracker):
    turns = [_reply("Reply 1", 70_000), _reply("Reply 2", 100_000)]
    async with (
        ScriptedAnthropic(settings, turns) as llm,
        ScriptedAnthropic(settings, [([text(_SUMMARY)], "end_turn")]) as summary_llm,
    ):
        await _compacted_session(settings, session_manager, cost_tracker, llm, summary_llm)

    summary = await cost_tracker.get_summary()
    assert summary.total_calls == 3  # the two turns and the summary
    assert summary.total_cache_read_tokens == 170_000  # the turns'; the summary call read none
    assert summary.total_input_tokens == 30


class _Memories:
    """A memory store that records what it is asked to keep."""

    def __init__(self) -> None:
        self.stored: list[dict[str, Any]] = []

    async def store_memory(self, **kwargs: Any) -> str:
        self.stored.append(kwargs)
        return "mem-1"


@pytest.mark.parametrize("memory", [True, False])
async def test_the_summary_is_a_memory_only_with_memory_on(settings, session_manager, cost_tracker, memory):
    await _seed(session_manager, "user1", "test")
    memories = _Memories()
    turns = [_reply("Reply 1", 100_000)]
    async with (
        ScriptedAnthropic(settings, turns) as llm,
        ScriptedAnthropic(settings, [([text(_SUMMARY)], "end_turn")]) as summary_llm,
    ):
        compactor = _compactor(summary_llm.provider, cost_tracker, session_manager, memories)
        agent = Agent(settings, llm.provider, session_manager, cost_tracker, ToolRegistry(), compactor=compactor)
        await agent.handle_message("user1", "test", "turn 1", memory=memory)
        await agent.wait_compactions()

    session = await session_manager.get_or_create("user1", "test")
    assert session.messages[0].content == f"[Previous conversation summary]\n{_SUMMARY}"  # compacted either way
    expected = [{"user_id": "user1", "content": _SUMMARY, "category": "conversation_summary"}] if memory else []
    assert memories.stored == expected


async def test_a_failed_summary_keeps_the_history_and_saves_nothing(settings, session_manager, cost_tracker, caplog):
    turns = [_reply("Reply 1", 70_000), _reply("Reply 2", 100_000)]
    async with (
        ScriptedAnthropic(settings, turns) as llm,
        ScriptedAnthropic(settings, [400]) as summary_llm,
    ):
        await _compacted_session(settings, session_manager, cost_tracker, llm, summary_llm)

    assert len(summary_llm.requests) == 1  # precondition: the summary was asked for, and failed
    session = await session_manager.get_or_create("user1", "test")
    assert len(session.messages) == 14
    assert session.messages[0].content == _earlier(0)
    stored = await session_manager._store.load("test:user1", user_id="user1", channel="test", legacy_fallback=False)
    assert stored is not None
    assert len(stored["messages"]) == 14
    assert any(
        "no summary, history kept; compaction will be retried after a later turn" in r.getMessage()
        for r in caplog.records
    )


async def test_a_later_turn_over_the_limit_retries_the_compaction(settings, session_manager, cost_tracker):
    turns = [_reply("Reply 1", 70_000), _reply("Reply 2", 100_000), _reply("Reply 3", 100_000)]
    async with (
        ScriptedAnthropic(settings, turns) as llm,
        ScriptedAnthropic(settings, [400, ([text(_SUMMARY)], "end_turn")]) as summary_llm,
    ):
        agent = await _compacted_session(settings, session_manager, cost_tracker, llm, summary_llm)
        await agent.handle_message("user1", "test", "turn 3", memory=False)
        await agent.wait_compactions()

    assert len(summary_llm.requests) == 2
    session = await session_manager.get_or_create("user1", "test")
    assert len(session.messages) == 11
    assert session.messages[0].content == f"[Previous conversation summary]\n{_SUMMARY}"
    assert session.messages[1].content == _earlier(6)


async def test_a_long_session_is_never_cut_by_message_count(tmp_path):
    from pincer.core.session import SessionManager

    manager = SessionManager(tmp_path / "test.db")
    await manager.initialize()
    try:
        session = await manager.get_or_create("user1", "test")
        for index in range(200):  # four times the old cap of 50: no cut at any length
            role = MessageRole.USER if index % 2 == 0 else MessageRole.ASSISTANT
            await manager.add_message(session, LLMMessage(role=role, content=f"message {index}"))
        assert len(session.messages) == 200
    finally:
        await manager.close()

    reloaded = SessionManager(tmp_path / "test.db")
    await reloaded.initialize()
    try:
        stored = await reloaded.get_or_create("user1", "test")
    finally:
        await reloaded.close()
    assert [m.content for m in stored.messages] == [f"message {i}" for i in range(200)]


class _GatedSummary:
    """A summary model that answers only once released, so the test can act while it runs."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def complete(self, **_kwargs: Any) -> LLMResponse:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return LLMResponse(
            content=_SUMMARY,
            provider="anthropic",
            request_model="claude-haiku-4-5-20251001",
            input_tokens=10,
            output_tokens=5,
        )


async def test_a_turn_during_the_summary_runs_on_the_full_history_and_survives_the_swap(
    settings, session_manager, cost_tracker
):
    await _seed(session_manager, "user1", "test")
    gated = _GatedSummary()
    async with ScriptedAnthropic(settings, [_reply("Reply 1", 100_000), _reply("Reply 2", 1)]) as llm:
        agent = Agent(
            settings,
            llm.provider,
            session_manager,
            cost_tracker,
            ToolRegistry(),
            compactor=_compactor(gated, cost_tracker, session_manager),
        )
        await agent.handle_message("user1", "test", "turn 1", memory=False)
        await asyncio.wait_for(gated.started.wait(), timeout=5)
        # Not blocked by the summary call
        await asyncio.wait_for(agent.handle_message("user1", "test", "turn 2", memory=False), timeout=5)
        gated.release.set()
        await asyncio.wait_for(agent.wait_compactions(), timeout=5)

    assert llm.requests[1]["messages"][0]["content"] == _earlier(0)  # turn 2 sent the full history
    session = await session_manager.get_or_create("user1", "test")
    assert session.messages[0].content == f"[Previous conversation summary]\n{_SUMMARY}"
    assert session.messages[1].content == _earlier(6)
    assert [m.content for m in session.messages[-4:]] == ["turn 1", "Reply 1", "turn 2", "Reply 2"]
    assert len(session.messages) == 9


async def test_a_history_changed_during_the_summary_discards_it(settings, session_manager, cost_tracker, caplog):
    await _seed(session_manager, "user1", "test")
    caplog.set_level(logging.INFO, logger="pincer.core.compaction")
    gated = _GatedSummary()
    async with ScriptedAnthropic(settings, [_reply("Reply 1", 100_000)]) as llm:
        agent = Agent(
            settings,
            llm.provider,
            session_manager,
            cost_tracker,
            ToolRegistry(),
            compactor=_compactor(gated, cost_tracker, session_manager),
        )
        await agent.handle_message("user1", "test", "turn 1", memory=False)
        await asyncio.wait_for(gated.started.wait(), timeout=5)
        session = await session_manager.get_or_create("user1", "test")
        # As a tool-pair repair would: the oldest message is a new object now
        edited = [LLMMessage(role=MessageRole.USER, content="edited"), *session.messages[1:]]
        session.messages = edited
        gated.release.set()
        await asyncio.wait_for(agent.wait_compactions(), timeout=5)

    assert session.messages == edited
    assert any("compaction discarded" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("path", ["stream", "voice"])
async def test_streamed_and_voice_turns_compact_after_the_reply_even_when_the_reader_stops_at_done(
    settings, session_manager, cost_tracker, path
):
    settings.voice_turn_model = ""  # hermetic: a developer .env may set an override
    settings.voice_max_response_tokens = 220
    await _seed(session_manager, "user1", path)
    # The streamed chat makes a tool-loop request, then streams its final reply
    script = [_reply("Reply 1", 100_000)] * (2 if path == "stream" else 1)
    async with (
        ScriptedAnthropic(settings, script) as llm,
        ScriptedAnthropic(settings, [([text(_SUMMARY)], "end_turn")]) as summary_llm,
    ):
        compactor = _compactor(summary_llm.provider, cost_tracker, session_manager)
        agent = Agent(settings, llm.provider, session_manager, cost_tracker, ToolRegistry(), compactor=compactor)
        if path == "stream":
            stream = agent.handle_message_stream("user1", path, "turn 1", memory=False)
        else:
            stream = agent.stream_voice_turn("user1", path, "turn 1")
        async with aclosing(stream):
            async for chunk in stream:
                if chunk.type == StreamEventType.DONE:
                    assert summary_llm.requests == []  # nothing before the reply is out
                    break
        await agent.wait_compactions()

    session = await session_manager.get_or_create("user1", path)
    assert session.messages[0].content == f"[Previous conversation summary]\n{_SUMMARY}"
    assert session.messages[-2].content == "turn 1"
    assert session.messages[-1].content == "Reply 1"


async def test_with_the_budget_spent_the_history_is_kept_without_a_summary_call(settings, session_manager, tmp_path):
    from pincer.config.pricing import load_price_table
    from pincer.llm.cost_tracker import CostTracker

    # A budget the turn's own call crosses: it may run (nothing spent yet), and it is recorded
    costs = CostTracker(tmp_path / "budget.db", daily_budget=1e-9, prices=load_price_table())
    await costs.initialize()
    await _seed(session_manager, "user1", "test")
    try:
        async with (
            ScriptedAnthropic(settings, [_reply("Reply 1", 100_000)]) as llm,
            ScriptedAnthropic(settings, []) as summary_llm,
        ):
            compactor = _compactor(summary_llm.provider, costs, session_manager)
            agent = Agent(settings, llm.provider, session_manager, costs, ToolRegistry(), compactor=compactor)
            await agent.handle_message("user1", "test", "turn 1", memory=False)
            assert await costs.budget_reached()  # precondition: the turn's call reached the budget
            await agent.wait_compactions()
    finally:
        await costs.close()

    assert summary_llm.requests == []
    session = await session_manager.get_or_create("user1", "test")
    assert [m.content for m in session.messages] == [_earlier(i) for i in range(10)] + ["turn 1", "Reply 1"]


def test_the_compaction_target_must_be_below_its_limit():
    from pydantic import ValidationError

    from pincer.config.tools import ToolSettings

    defaults = ToolSettings()
    assert (defaults.compact_at_tokens, defaults.compact_to_tokens) == (80_000, 50_000)
    with pytest.raises(ValidationError, match=r"compact_to_tokens \(80000\) must be below compact_at_tokens \(80000\)"):
        ToolSettings(compact_at_tokens=80_000, compact_to_tokens=80_000)
    with pytest.raises(ValidationError, match="greater than or equal to 1000"):
        ToolSettings(compact_at_tokens=0)


class _Router:
    def __init__(self, provider) -> None:
        self._provider = provider

    def get_summarizer(self):
        return self._provider, "claude-haiku-4-5-20251001"

    def is_free(self, name: str) -> bool:
        return False


@pytest.mark.parametrize(("threshold", "warned"), [(20, True), (None, False)])
async def test_a_summary_threshold_still_set_is_warned_about_once_at_startup(
    settings, session_manager, cost_tracker, caplog, threshold, warned
):
    from pincer.core.compaction import build_compactor

    settings.summary_threshold = threshold
    async with ScriptedAnthropic(settings, []) as summary_llm:
        compactor = build_compactor(settings, _Router(summary_llm.provider), cost_tracker, session_manager, None)

    assert isinstance(compactor, Compactor)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    expected = (
        "PINCER_SUMMARY_THRESHOLD no longer has an effect: history is compacted by prompt tokens "
        "(PINCER_COMPACT_AT_TOKENS / PINCER_COMPACT_TO_TOKENS)"
    )
    assert warnings == ([expected] if warned else [])


async def test_a_memory_store_error_is_logged_and_the_compaction_still_applies(
    settings, session_manager, cost_tracker, caplog
):
    class _FailingMemories:
        async def store_memory(self, **_kwargs: Any) -> str:
            raise RuntimeError("embedding failed")

    await _seed(session_manager, "user1", "test")
    async with (
        ScriptedAnthropic(settings, [_reply("Reply 1", 100_000)]) as llm,
        ScriptedAnthropic(settings, [([text(_SUMMARY)], "end_turn")]) as summary_llm,
    ):
        compactor = _compactor(summary_llm.provider, cost_tracker, session_manager, _FailingMemories())
        agent = Agent(settings, llm.provider, session_manager, cost_tracker, ToolRegistry(), compactor=compactor)
        result = await agent.handle_message("user1", "test", "turn 1", memory=True)
        await agent.wait_compactions()

    assert result.text.startswith("Reply 1")
    session = await session_manager.get_or_create("user1", "test")
    assert session.messages[0].content == f"[Previous conversation summary]\n{_SUMMARY}"
    failures = [r for r in caplog.records if "as a memory failed" in r.getMessage()]
    assert len(failures) == 1
    assert failures[0].exc_info is not None


async def test_shutdown_cancels_a_pending_compaction_and_leaves_the_session_as_it_was(
    settings, session_manager, cost_tracker, caplog
):
    await _seed(session_manager, "user1", "test")
    gated = _GatedSummary()
    async with ScriptedAnthropic(settings, [_reply("Reply 1", 100_000)]) as llm:
        agent = Agent(
            settings,
            llm.provider,
            session_manager,
            cost_tracker,
            ToolRegistry(),
            compactor=_compactor(gated, cost_tracker, session_manager),
        )
        await agent.handle_message("user1", "test", "turn 1", memory=False)
        await asyncio.wait_for(gated.started.wait(), timeout=5)  # precondition: the summary is running
        session = await session_manager.get_or_create("user1", "test")
        before = list(session.messages)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            await agent.cancel_compactions()
            await asyncio.wait_for(agent.wait_compactions(), timeout=1)  # nothing left running
            gc.collect()

    assert session.messages == before
    assert [str(w.message) for w in caught if "never awaited" in str(w.message)] == []
    assert [r.getMessage() for r in caplog.records if "Task was destroyed" in r.getMessage()] == []


def test_the_api_lifespan_cancels_the_agents_compactions(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock, MagicMock

    from fastapi.testclient import TestClient

    from pincer.api.server import create_app
    from pincer.config import get_settings_relaxed

    monkeypatch.chdir(tmp_path)
    get_settings_relaxed.cache_clear()
    app = create_app()
    agent = MagicMock(spec=Agent)
    agent.cancel_compactions = AsyncMock()
    app.state.agent = agent
    try:
        with TestClient(app):
            agent.cancel_compactions.assert_not_awaited()  # only at shutdown
    finally:
        get_settings_relaxed.cache_clear()

    agent.cancel_compactions.assert_awaited_once()


async def test_the_rate_is_measured_on_what_the_request_sent(settings, cost_tracker, tmp_path):
    """The reviewer's case (PR #366) was a trim between the request and the compaction. Nothing trims a
    turn's history any more; the tokens-per-character rate still comes from the 51 messages the
    request sent, and the cut is chosen on the 52 the session holds after the reply."""
    from pincer.core.session import SessionManager

    sessions = SessionManager(tmp_path / "long.db")
    await sessions.initialize()
    try:
        session = await sessions.get_or_create("user1", "test")
        for index in range(50):
            role = MessageRole.USER if index % 2 == 0 else MessageRole.ASSISTANT
            head = f"message {index} "
            await sessions.add_message(session, LLMMessage(role=role, content=head + "x" * (10_000 - len(head))))
        # 10 uncached + 110,450 read = 110,460: 0.22 tokens per character of what was sent
        async with (
            ScriptedAnthropic(settings, [_reply("Reply 1", 110_450)]) as llm,
            ScriptedAnthropic(settings, [([text(_SUMMARY)], "end_turn")]) as summary_llm,
        ):
            compactor = _compactor(summary_llm.provider, cost_tracker, sessions)
            agent = Agent(settings, llm.provider, sessions, cost_tracker, ToolRegistry(), compactor=compactor)
            await agent.handle_message("user1", "test", "turn 1", memory=False)
            await agent.wait_compactions()
        assert len(llm.requests[0]["messages"]) == 51  # precondition: the request carried all 51
    finally:
        await sessions.close()

    assert len(session.messages) == 24  # the summary + the newest 23 of the 52: 29 summarized
    assert session.messages[0].content == f"[Previous conversation summary]\n{_SUMMARY}"
    assert session.messages[1].content.startswith("message 29 ")


def test_the_rate_counts_the_thinking_a_request_replayed():
    """A request resends the thinking the history keeps: its tokens are in the prompt, so its
    characters must be in the calibration."""
    thought = {"type": "thinking", "thinking": "t" * 3_000, "signature": "sig"}
    sent = [
        LLMMessage(role=MessageRole.USER, content="u" * 1_000),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 1_000, raw=[thought], wire="anthropic:x"),
    ]

    last = LastRequest.measure(5_000, sent, overhead_chars=0)

    assert last.tokens_per_char == 5_000 / 5_003  # 1,000 + 1,000 + 3,000 characters and the 3-character signature


# ── what a request carries, beyond text: the size estimate behind every cut (PR #379 review) ─────────


def _rate(prompt_tokens: int, *messages: LLMMessage) -> float:
    return LastRequest.measure(prompt_tokens, list(messages), overhead_chars=0).tokens_per_char


def test_a_photo_counts_as_the_characters_of_its_tokens():
    from pincer.core.compaction import PHOTO_CHARS
    from pincer.llm.base import ImageContent

    photo = LLMMessage(
        role=MessageRole.USER, content="u" * 1_000, images=[ImageContent.from_bytes(b"jpeg bytes", "image/jpeg")]
    )

    assert PHOTO_CHARS == 16_000  # an estimate (a photo at the 2,576 px cap is about 4,600 tokens)
    assert _rate(17_000, photo) == 1.0  # 1,000 characters of text + one photo


def test_a_compacted_openai_window_counts_its_encrypted_item_and_the_messages_it_keeps():
    from pincer.llm.openai_responses import WINDOW_NOTICE

    window = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "w" * 2_000}]},
        {"type": "compaction", "id": "cmp_1", "encrypted_content": "E" * 40_000},
    ]
    message = LLMMessage(role=MessageRole.SYSTEM, content=WINDOW_NOTICE, raw=window, wire="openai:gpt-6")

    assert _rate(42_000, message) == 1.0  # not the notice's few characters


def test_a_compaction_block_counts_its_content_and_signature():
    block = {"type": "compaction", "content": "S" * 5_000, "signature": "G" * 3_000}
    message = LLMMessage(role=MessageRole.SYSTEM, content="[summary]\n" + "S" * 5_000, raw=[block], wire="anthropic:x")

    assert _rate(8_000, message) == 1.0


def test_encrypted_reasoning_counts_but_the_text_and_calls_of_the_raw_output_do_not_count_twice():
    answer = [{"type": "output_text", "text": "a" * 1_000}]
    raw = [
        {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "R" * 5_000},
        {"type": "message", "role": "assistant", "content": answer},
        {"type": "function_call", "call_id": "c1", "name": "search", "arguments": "{}"},
    ]
    call = ToolCall(id="c1", name="search", arguments={})
    message = LLMMessage(role=MessageRole.ASSISTANT, content="a" * 1_000, tool_calls=[call], raw=raw, wire="openai:x")
    calls = len(json.dumps([call.to_dict()]))

    assert _rate(1_000 + calls + 5_000, message) == 1.0


def test_an_anthropic_assistant_message_counts_its_thinking_once_beside_its_text_and_tool_calls():
    call = ToolCall(id="toolu_1", name="search", arguments={"q": "x"})
    raw = [
        {"type": "thinking", "thinking": "t" * 3_000, "signature": "sig"},
        {"type": "redacted_thinking", "data": "d" * 500},
        {"type": "text", "text": "a" * 1_000},
        {"type": "tool_use", "id": "toolu_1", "name": "search", "input": {"q": "x"}},
    ]
    message = LLMMessage(
        role=MessageRole.ASSISTANT, content="a" * 1_000, tool_calls=[call], raw=raw, wire="anthropic:x"
    )
    calls = len(json.dumps([call.to_dict()]))

    assert _rate(1_000 + calls + 3_003 + 500, message) == 1.0


def test_the_cut_of_a_photo_turn_saves_what_the_photo_cost():
    """The first turn holds the photo that made the prompt big: dropping that one turn is enough."""
    from pincer.core.compaction import choose_hard_cut
    from pincer.llm.base import ImageContent

    photo = ImageContent.from_bytes(b"jpeg bytes", "image/jpeg")
    messages = [
        LLMMessage(role=MessageRole.USER, content="u" * 100, images=[photo]),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 100),
        LLMMessage(role=MessageRole.USER, content="u" * 100),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 100),
        LLMMessage(role=MessageRole.USER, content="u" * 100),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 100),
    ]
    last = LastRequest.measure(16_600, messages, overhead_chars=0)

    assert choose_hard_cut(messages, last, target_tokens=1_000) == 2  # the photo turn only


def test_a_photo_inside_a_stored_window_counts_as_a_photo_not_as_its_data_url():
    """A Responses window keeps the user items it was made from, photos included: the base64 of a photo
    is not text, and counts what a photo costs (PR #379 review, round 2)."""
    from pincer.core.compaction import PHOTO_CHARS
    from pincer.llm.openai_responses import WINDOW_NOTICE

    data_url = "data:image/jpeg;base64," + "D" * 4_000_000
    window = [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "w" * 2_000},
                {"type": "input_image", "image_url": data_url, "detail": "auto"},
            ],
        },
        {"type": "compaction", "id": "cmp_1", "encrypted_content": "E" * 40_000},
    ]
    message = LLMMessage(role=MessageRole.SYSTEM, content=WINDOW_NOTICE, raw=window, wire="openai:gpt-6")

    assert _rate(42_000 + PHOTO_CHARS, message) == 1.0


def test_an_anthropic_image_block_inside_stored_raw_counts_as_a_photo_too():
    from pincer.core.compaction import PHOTO_CHARS

    block = {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "D" * 900_000}}
    message = LLMMessage(role=MessageRole.SYSTEM, content="[summary]", raw=[block, {"type": "x", "v": "v" * 100}])

    assert _rate(PHOTO_CHARS + 100, message) == 1.0


def _sent_to(provider: str, model: str):
    from pincer.core.compaction import SentRequest

    return SentRequest(provider, model, None, None)


def test_the_raw_output_of_another_wire_is_not_counted_because_it_is_not_sent():
    """A message is replayed with its thinking only on the wire that made it (`llm.replay`): on another one
    only its text goes out, and the rate must not divide the prompt over characters that were not in it."""
    thought = {"type": "thinking", "thinking": "t" * 5_000, "signature": "sig"}
    sent = [LLMMessage(role=MessageRole.ASSISTANT, content="a" * 1_000, raw=[thought], wire="anthropic:x")]

    same = LastRequest.measure(6_003, sent, 0, request=_sent_to("anthropic", "x"))
    other = LastRequest.measure(1_000, sent, 0, request=_sent_to("anthropic", "y"))

    assert same.tokens_per_char == 1.0
    assert other.tokens_per_char == 1.0  # the text only


def test_a_window_of_another_wire_counts_as_its_notice():
    from pincer.llm.openai_responses import WINDOW_NOTICE

    window = [{"type": "compaction", "id": "cmp_1", "encrypted_content": "E" * 40_000}]
    message = LLMMessage(role=MessageRole.SYSTEM, content=WINDOW_NOTICE, raw=window, wire="openai:gpt-6")

    foreign = LastRequest.measure(len(WINDOW_NOTICE), [message], 0, request=_sent_to("anthropic", "claude"))
    own = LastRequest.measure(40_000, [message], 0, request=_sent_to("openai", "gpt-6"))

    assert foreign.tokens_per_char == 1.0
    assert own.tokens_per_char == 1.0


def test_the_hard_cut_does_not_credit_the_thinking_a_request_to_another_wire_never_carried():
    from pincer.core.compaction import choose_hard_cut

    thought = {"type": "thinking", "thinking": "t" * 50_000, "signature": ""}
    messages = [
        LLMMessage(role=MessageRole.USER, content="u" * 100),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 100, raw=[thought], wire="other:x"),
        LLMMessage(role=MessageRole.USER, content="u" * 100),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 100),
        LLMMessage(role=MessageRole.USER, content="u" * 100),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 100),
        LLMMessage(role=MessageRole.USER, content="u" * 100),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 100),
    ]
    last = LastRequest.measure(800, messages, 0, request=_sent_to("anthropic", "a"))

    assert last.tokens_per_char == 1.0  # 800 characters of text were sent
    # 800 -> under 500 takes two turns (200 each); the old thinking was never in the prompt, so it saves nothing
    assert choose_hard_cut(messages, last, target_tokens=500) == 4


def test_the_summary_cut_does_not_credit_the_thinking_a_request_to_another_wire_never_carried():
    from pincer.core.compaction import _SUMMARY_MAX_TOKENS, choose_cut

    thought = {"type": "thinking", "thinking": "t" * 50_000, "signature": ""}
    messages = [
        LLMMessage(role=MessageRole.USER, content="u" * 100),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 100, raw=[thought], wire="other:x"),
        LLMMessage(role=MessageRole.USER, content="u" * 100),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 100),
        LLMMessage(role=MessageRole.USER, content="u" * 100),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 100),
        LLMMessage(role=MessageRole.USER, content="u" * 100),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * 100),
    ]
    last = LastRequest.measure(800, messages, 0, request=_sent_to("anthropic", "a"))

    # 800 characters + the room for the summary, down to 450 + that room: four messages of 100
    assert choose_cut(messages, last, target_tokens=_SUMMARY_MAX_TOKENS + 450) == 4


def test_the_size_of_a_stored_output_is_worked_out_once_per_message_not_after_every_request():
    """`LastRequest.measure` sizes the whole history after each request of a tool loop; a stored message never
    changes, so the walk over its blocks is not repeated (PR #379 review, round 2)."""
    from pincer.core import compaction

    thought = {"type": "thinking", "thinking": "t" * 3_000, "signature": "sig"}
    history = [
        LLMMessage(role=MessageRole.ASSISTANT, content="a", raw=[thought], wire="anthropic:x") for _ in range(50)
    ] + [LLMMessage(role=MessageRole.USER, content="no raw")]
    walks = 0
    real = compaction._text_len

    def counting(value):
        nonlocal walks
        walks += 1
        return real(value)

    compaction._text_len = counting
    try:
        first = [compaction._chars(m) for m in history]
        walks_first = walks
        second = [compaction._chars(m) for m in history]
    finally:
        compaction._text_len = real

    assert first == second == [3_004] * 50 + [len("no raw")]
    assert walks_first > 0  # precondition: the first pass did walk the blocks
    assert walks == walks_first  # the second one did not


def test_the_cached_size_is_not_part_of_a_message_its_saved_form_or_its_equality():
    from pincer.core.compaction import _chars

    raw = [{"type": "thinking", "thinking": "t" * 100, "signature": "s"}]
    measured = LLMMessage(role=MessageRole.ASSISTANT, content="a", raw=raw, wire="anthropic:x")
    fresh = LLMMessage(role=MessageRole.ASSISTANT, content="a", raw=raw, wire="anthropic:x")
    _chars(measured)

    assert measured == fresh
    assert measured.to_dict() == fresh.to_dict()
    assert "raw_chars" not in repr(measured)
    assert LLMMessage.from_dict(measured.to_dict()) == fresh


# ── a Responses history joined from two holds two windows; only the last sends its encrypted item (round 4) ──

_RESPONSES = "openai:gpt-6"


def _window(kept: int, encrypted: int) -> LLMMessage:
    """What `/responses/compact` returned: a user message it kept and the encrypted item."""
    from pincer.llm.openai_responses import WINDOW_NOTICE

    raw = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "w" * kept}]},
        {"type": "compaction", "id": "cmp_1", "encrypted_content": "E" * encrypted},
    ]
    return LLMMessage(role=MessageRole.SYSTEM, content=WINDOW_NOTICE, raw=raw, wire=_RESPONSES)


def _pair(size: int) -> list[LLMMessage]:
    return [
        LLMMessage(role=MessageRole.USER, content="u" * size),
        LLMMessage(role=MessageRole.ASSISTANT, content="a" * size),
    ]


def _joined_history() -> list[LLMMessage]:
    """[W1 (2,000 kept + 60,000 encrypted), 2 turns, W2 (1,000 + 40,000), 3 turns, the last question]."""
    last = LLMMessage(role=MessageRole.USER, content="last")
    return [_window(2_000, 60_000), *_pair(1_000), *_pair(1_000), _window(1_000, 40_000), *_pair(1_000) * 3, last]


def _characters_sent(messages: list[LLMMessage]) -> int:
    """The characters of text the real Responses request for `messages` carries."""
    from pincer.core.compaction import _text_len
    from pincer.llm.openai_responses import convert_messages_to_responses

    return sum(_text_len(item) for item in convert_messages_to_responses(messages, _RESPONSES))


def test_an_earlier_window_counts_the_messages_it_sends_not_its_encrypted_item():
    from pincer.llm.openai_responses import WINDOW_NOTICE

    messages = [_window(2_000, 60_000), *_pair(100), _window(1_000, 40_000), *_pair(100)]
    # W1 sends its 2,000 kept characters and the notice, W2 all 41,000, the four turn messages 100 each
    sent = 2_000 + len(WINDOW_NOTICE) + 41_000 + 400

    last = LastRequest.measure(sent, messages, 0, request=_sent_to("openai", "gpt-6"))

    assert last.tokens_per_char == 1.0  # not the prompt spread over W1's 60,000 encrypted characters


def test_what_is_counted_for_a_joined_history_is_what_its_request_carries():
    messages = _joined_history()

    last = LastRequest.measure(_characters_sent(messages), messages, 0, request=_sent_to("openai", "gpt-6"))

    assert last.tokens_per_char == 1.0


def test_the_compaction_cut_of_a_joined_history_saves_what_the_first_window_really_sends():
    from pincer.core.compaction import choose_cut

    messages = _joined_history()
    sent = _characters_sent(messages)
    last = LastRequest.measure(sent, messages, 0, request=_sent_to("openai", "gpt-6"))

    # W1 saves 2,000 + the notice, each turn message 1,000: the target is met after W1 and two more messages
    assert choose_cut(messages, last, sent + 2_048 - 4_000) == 3


def test_the_hard_cut_of_a_joined_history_saves_what_a_turn_really_sends():
    from pincer.core.compaction import choose_hard_cut

    messages = _joined_history()
    sent = _characters_sent(messages)
    last = LastRequest.measure(sent, messages, 0, request=_sent_to("openai", "gpt-6"))

    # W1 saves its 2,000 retained characters (it stays as its notice), the first two turn messages 1,000 each: the
    # target is met at the 3rd message
    assert choose_hard_cut(messages, last, sent - 3_500) == 3


def test_a_single_window_counts_in_full():
    messages = [_window(2_000, 60_000), *_pair(100)]

    last = LastRequest.measure(_characters_sent(messages), messages, 0, request=_sent_to("openai", "gpt-6"))

    assert _characters_sent(messages) > 62_000
    assert last.tokens_per_char == 1.0


# ── a cut drops an earlier window's retained messages, keeping its notice (round 5) ──


def _two_windows_with_turns() -> list[LLMMessage]:
    """[W1 (50,000 kept), 2 pairs, W2 (1,000 kept), 2 pairs, the last question]; every turn message is 1,000."""
    last = LLMMessage(role=MessageRole.USER, content="last")
    return [_window(50_000, 10), *_pair(1_000), *_pair(1_000), _window(1_000, 10), *_pair(1_000), *_pair(1_000), last]


def test_a_cut_keeps_an_earlier_window_as_its_notice_and_the_last_one_whole():
    from pincer.core.compaction import kept_summaries
    from pincer.llm.openai_responses import WINDOW_NOTICE

    messages = _two_windows_with_turns()
    first, second = messages[0], messages[5]

    both = kept_summaries(messages[:7], messages[7:])  # the cut passes both windows

    assert [m.content for m in both] == [WINDOW_NOTICE, WINDOW_NOTICE]
    assert both[0].raw == [] and both[0].wire == ""  # the first one's retained messages went with the cut
    assert both[1] is second  # the last window of the history stays whole
    only_first = kept_summaries(messages[:3], messages[3:])  # a later window is still in the history
    assert [m.raw for m in only_first] == [[]]
    alone = kept_summaries([first, *_pair(10)])  # nothing after it: it is the last
    assert alone == [first] and alone[0] is first


def test_the_hard_cut_counts_the_retained_messages_of_an_earlier_window_as_saved_by_the_cut():
    from pincer.core.compaction import choose_hard_cut

    messages = _two_windows_with_turns()
    sent = _characters_sent(messages)
    last = LastRequest.measure(sent, messages, 0, request=_sent_to("openai", "gpt-6"))

    # W1's 50,000 retained characters go with the cut, and two turn messages (1,000 each) more are enough
    assert choose_hard_cut(messages, last, sent - 51_500) == 3


def test_the_size_of_an_earlier_windows_encrypted_item_is_worked_out_once(monkeypatch: pytest.MonkeyPatch):
    """The earlier-window count measures the compaction item, and `_sizes` runs after every request: like
    `raw_chars` it is kept on the message (PR #379 review, round 5). Counted as the measurements of a compaction
    item through `_text_len`, the one place that measures a stored block."""
    from pincer.core import compaction

    measured = 0
    real = compaction._text_len

    def counting(value):
        nonlocal measured
        if isinstance(value, dict) and value.get("type") == "compaction":
            measured += 1
        return real(value)

    monkeypatch.setattr(compaction, "_text_len", counting)
    first, second = _window(2_000, 60_000), _window(1_000, 40_000)
    messages = [first, *_pair(100), second, *_pair(100)]

    once = compaction._sizes(messages, _RESPONSES)
    first_time = measured
    for _ in range(10):
        assert compaction._sizes(messages, _RESPONSES) == once

    assert first_time >= 2  # precondition: both windows were measured by the first call
    assert measured == first_time  # the next ten measured nothing
    assert once[0] == 2_000 + len(first.content)  # and the cached length is the right one


def test_the_cached_size_of_a_windows_encrypted_item_is_not_part_of_what_a_message_is():
    from pincer.core.compaction import _sizes

    window = _window(10, 100)
    _sizes([window, *_pair(10), _window(10, 100)], _RESPONSES)

    assert window.compaction_chars == 100
    assert "compaction_chars" not in window.to_dict()
    assert "compaction_chars" not in repr(window)
    assert window == _window(10, 100)  # not compared


async def test_the_summary_request_to_a_claude_summary_model_carries_no_temperature(
    settings, session_manager, cost_tracker
):
    """The summarizer still asks for a temperature of 0.3; the Anthropic wire does not send it."""
    await _seed(session_manager, "user1", "test")
    async with ScriptedAnthropic(settings, [([text(_SUMMARY)], "end_turn")]) as summary_llm:
        compactor = Compactor(
            summary_llm.provider,
            "claude-haiku-4-5-20251001",
            cost_tracker,
            session_manager,
            None,
            provider="anthropic",
            is_free=False,
            at_tokens=80_000,
            to_tokens=50_000,
        )
        session = await session_manager.get_or_create("user1", "test")
        outcome = await compactor.compact(session, LastRequest.measure(100_000, list(session.messages), 0))

    assert outcome is CompactionOutcome.COMPACTED  # the summary request was really made
    assert [r["model"] for r in summary_llm.requests] == ["claude-haiku-4-5-20251001"]
    assert "temperature" not in summary_llm.requests[0]
