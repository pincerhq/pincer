"""Deferred tools in the agent: a conversation above the tool cap on `anthropic` with Sonnet 5.5 declares every
tool once, and the tools its turns pick reach the model through addition messages stored per message
(initiative sdk-upgrade-deferred-tools, slice 7). The provider's side is in `test_deferred_tools_wire.py`."""

from __future__ import annotations

import json
from typing import Any, cast

import pytest
from anthropic_sse import ScriptedAnthropic, text, tool_use
from tool_index_fakes import TOOLS, Manager

from pincer.core.agent import Agent
from pincer.llm.base import LLMMessage, MessageRole
from pincer.tools.registry import ToolRegistry
from pincer.tools.selection import ToolSelector

SONNET = "claude-sonnet-5-5"
DEFAULT_TOOL = "t0"
MEMORY_TOOL = "sqlite_vec_memory__store"
UNSELECTED = "google__get_message"  # a tool whose presence adds a hint to the system prompt
NAMES = [*TOOLS, MEMORY_TOOL, UNSELECTED]
BETA = "inline-tools-2026-09-15"


@pytest.fixture
def deferred_settings(settings):
    """Anthropic only, on Sonnet 5.5; seven tools at most, three of them kept free: a fresh list holds four.
    The registry has twelve, so every conversation is above the cap."""
    assert settings.default_provider == "anthropic"
    assert settings.fallback_providers == []
    return settings.model_copy(
        update={
            "anthropic_model": SONNET,
            "tool_selection_max": 7,
            "tool_selection_headroom": 3,
            "tool_selection_default": [DEFAULT_TOOL],
        }
    )


def _registry(names: list[str] | None = None) -> ToolRegistry:
    registry = ToolRegistry()
    for name in names or NAMES:

        async def handler() -> str:
            return "ok"

        registry.register(name=name, description=f"{name} tool", handler=handler)
    return registry


def _agent(settings, llm: ScriptedAnthropic, session_manager, cost_tracker, *, registry: ToolRegistry | None = None):
    agent = Agent(settings, llm.provider, session_manager, cost_tracker, registry or _registry())
    agent.tool_selector = ToolSelector(cast("Any", Manager([MEMORY_TOOL])), settings)
    return agent


def _replies(count: int) -> list[Any]:
    return [([text(f"Reply {n}")], "end_turn") for n in range(1, count + 1)]


def _declared(request: dict[str, Any]) -> list[str]:
    return [t["name"] for t in request["tools"]]


def _deferred(request: dict[str, Any]) -> list[str]:
    return [t["name"] for t in request["tools"] if t.get("defer_loading")]


def _roles(request: dict[str, Any]) -> list[str]:
    return [m["role"] for m in request["messages"]]


def _addition(*names: str) -> dict[str, Any]:
    blocks = [{"type": "tool_addition", "tool": {"type": "tool_reference", "name": n}} for n in names]
    return {"role": "system", "content": blocks}


def _additions(request: dict[str, Any]) -> list[tuple[int, list[str]]]:
    """Each addition message of the request: its position and the tools it names."""
    return [
        (i, [b["tool"]["name"] for b in m["content"]])
        for i, m in enumerate(request["messages"])
        if m["role"] == "system"
    ]


def _system(request: dict[str, Any]) -> str:
    return "".join(block["text"] for block in request["system"])


def _betas(llm: ScriptedAnthropic, n: int) -> set[str]:
    return set(llm.headers[n].get("anthropic-beta", "").split(","))


def _raw_tools(llm: ScriptedAnthropic, n: int) -> str:
    return json.dumps(json.loads(llm.raw_requests[n])["tools"], separators=(",", ":"))


async def _onboarded(session_manager) -> None:
    await session_manager.onboarding.complete("user1", "test", now=1.0)


async def _turns(agent: Agent, *words: str) -> None:
    for w in words:
        await agent.handle_message("user1", "test", w, memory=False)


async def test_a_conversation_declares_every_tool_once_and_surfaces_each_turn_s_picks_after_its_user_message(
    deferred_settings, session_manager, cost_tracker
):
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, _replies(2))
    async with llm:
        await _turns(_agent(deferred_settings, llm, session_manager, cost_tracker), "alpha", "beta")

    first, second = llm.requests
    for request in llm.requests:
        assert _declared(request) == NAMES  # every tool, in registry order, whatever the list holds
        assert _deferred(request) == [n for n in NAMES if n not in (DEFAULT_TOOL, MEMORY_TOOL)]
    assert _raw_tools(llm, 0) == _raw_tools(llm, 1)  # the same bytes after an addition
    assert BETA in _betas(llm, 0) and BETA in _betas(llm, 1)
    assert _roles(first) == ["user", "system"]
    assert first["messages"][1] == _addition("t5", "t6")  # right after the first user message
    assert _roles(second) == ["user", "system", "assistant", "user", "system"]
    assert second["messages"][4] == _addition("t8", "t2")  # right after the second one
    assert second["messages"][:3] == [*first["messages"], second["messages"][2]]  # the first turn, in place


async def test_the_system_prompt_is_the_same_bytes_whatever_a_conversation_picks_and_advertises_every_tool(
    deferred_settings, session_manager, cost_tracker
):
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, _replies(2))
    async with llm:
        await _turns(_agent(deferred_settings, llm, session_manager, cost_tracker), "alpha", "beta")

    first, second = llm.requests
    assert [m["role"] for m in second["messages"]].count("system") == 2  # precondition: an addition came between
    assert json.dumps(first["system"]) == json.dumps(second["system"])
    assert "google__" in _system(first)  # the hints of tools the conversation has not picked are in it


async def test_a_model_outside_the_allow_list_keeps_the_list_and_a_prompt_that_follows_it(
    deferred_settings, session_manager, cost_tracker
):
    settings = deferred_settings.model_copy(update={"anthropic_model": "claude-sonnet-5"})
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(settings, _replies(2))
    async with llm:
        await _turns(_agent(settings, llm, session_manager, cost_tracker), "alpha", "beta")

    first, second = llm.requests
    assert _declared(first) == [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL]  # the conversation's list, as in slice 6
    assert _declared(second) == [*_declared(first), "t8", "t2"]
    assert _deferred(first) == _deferred(second) == []
    assert [_roles(r) for r in llm.requests] == [["user"], ["user", "assistant", "user"]]
    assert BETA not in _betas(llm, 0)
    assert "google__" not in _system(first)
    session = await session_manager.get_or_create("user1", "test")
    # the record is written all the same (a failover to a deferring wire has it), and not sent
    assert [m.tool_additions for m in session.messages if m.role == MessageRole.USER] == [["t5", "t6"], ["t8", "t2"]]


async def test_a_registry_at_the_cap_declares_its_tools_normally_and_surfaces_nothing(
    deferred_settings, session_manager, cost_tracker
):
    await _onboarded(session_manager)
    names = [*TOOLS[:6], MEMORY_TOOL]  # seven: at the cap, not above it
    llm = ScriptedAnthropic(deferred_settings, _replies(2))
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker, registry=_registry(names))
        await _turns(agent, "alpha", "beta")

    for request in llm.requests:
        assert _declared(request) == names
        assert _deferred(request) == []
    assert [_roles(r) for r in llm.requests] == [["user"], ["user", "assistant", "user"]]
    assert BETA not in _betas(llm, 0)
    session = await session_manager.get_or_create("user1", "test")
    assert [m.tool_additions for m in session.messages if m.role == MessageRole.USER] == [[], []]


async def test_a_turn_that_picks_nothing_new_adds_no_message(deferred_settings, session_manager, cost_tracker):
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, _replies(2))
    async with llm:
        await _turns(_agent(deferred_settings, llm, session_manager, cost_tracker), "alpha", "alpha again")

    first, second = llm.requests
    assert _additions(first) == [(1, ["t5", "t6"])]  # precondition: the first turn surfaced two tools
    assert _roles(second) == ["user", "system", "assistant", "user"]  # nothing after the second user message
    assert _additions(second) == _additions(first)


async def test_a_tool_a_reselection_dropped_and_ranked_again_is_surfaced_once(
    deferred_settings, session_manager, cost_tracker
):
    """The fourth turn ranks what the first surfaced; the list was selected afresh in between (past the cap)."""
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, _replies(4))
    async with llm:
        await _turns(_agent(deferred_settings, llm, session_manager, cost_tracker), "alpha", "beta", "gamma", "alpha")

    requests = llm.requests
    assert [_additions(r) for r in requests][2] == [(1, ["t5", "t6"]), (4, ["t8", "t2"]), (7, ["t3", "t9"])]
    session = await session_manager.get_or_create("user1", "test")
    assert json.loads(session.metadata["tool_list"]) == [DEFAULT_TOOL, "t3", "t9", MEMORY_TOOL, "t5", "t6"]
    # precondition: the list the fourth turn selected holds t5 and t6 again, and they are not in the third's
    assert [m.tool_additions for m in session.messages if m.role == MessageRole.USER][3] == []
    assert _additions(requests[3]) == _additions(requests[2])  # no new addition after the fourth user message
    assert _roles(requests[3])[-1] == "user"


async def test_a_message_that_left_the_history_takes_its_record_and_the_next_turn_surfaces_what_is_missing(
    deferred_settings, session_manager, cost_tracker
):
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, _replies(3))
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker)
        await _turns(agent, "alpha", "beta")
        session = await session_manager.get_or_create("user1", "test")
        session.messages = session.messages[2:]  # the first turn is cut: a shrink, a repair or a cut did it
        await session_manager.save(session)
        await _turns(agent, "beta")

    third = llm.requests[2]
    assert [m["role"] for m in third["messages"]] == ["user", "system", "assistant", "user", "system"]
    assert _additions(third) == [(1, ["t8", "t2"]), (4, ["t5", "t6"])]  # the cut turn's tools, and only those
    assert _declared(third) == NAMES


async def test_after_a_compaction_the_next_turn_surfaces_the_whole_list_once_and_the_list_is_unchanged(
    deferred_settings, session_manager, cost_tracker
):
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, _replies(3))
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker)
        await _turns(agent, "alpha", "beta")
        session = await session_manager.get_or_create("user1", "test")
        listed = session.metadata["tool_list"]
        window = LLMMessage(role=MessageRole.SYSTEM, content="[summary of the conversation]")
        assert await session_manager.compact(session, list(session.messages), window)  # every message replaced
        await _turns(agent, "beta")

    third = llm.requests[2]
    assert _additions(third) == [(1, ["t5", "t6", "t8", "t2"])]  # the whole non-core list, in one message, last
    assert _roles(third) == ["user", "system"]  # the summary and the new turn's words are one user message
    session = await session_manager.get_or_create("user1", "test")
    assert session.metadata["tool_list"] == listed


async def test_a_list_built_on_the_openai_wire_is_surfaced_whole_by_its_first_deferred_turn(
    deferred_settings, session_manager, cost_tracker
):
    """Its conversation has a tool list and no record on any message."""
    await _onboarded(session_manager)
    session = await session_manager.get_or_create("user1", "test")
    kept = [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL, "t8", "t2"]
    session.metadata["tool_list"] = json.dumps(kept)
    await session_manager.add_messages(
        session,
        [LLMMessage(role=MessageRole.USER, content="earlier"), LLMMessage(role=MessageRole.ASSISTANT, content="ok")],
    )
    llm = ScriptedAnthropic(deferred_settings, _replies(1))
    async with llm:
        await _turns(_agent(deferred_settings, llm, session_manager, cost_tracker), "alpha")

    [request] = llm.requests
    assert [_roles(request)] == [["user", "assistant", "user", "system"]]
    assert _additions(request) == [(3, ["t5", "t6", "t8", "t2"])]  # every non-core tool of the list, in one message
    assert _declared(request) == NAMES


async def test_the_additions_are_sent_again_in_place_after_a_restart(deferred_settings, session_manager, cost_tracker):
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, _replies(3))
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker)
        await _turns(agent, "alpha", "beta")
        await session_manager.evict("test:user1")  # a restart: the session is read from the store
        await _turns(agent, "gamma")

    second, third = json.loads(llm.raw_requests[1]), json.loads(llm.raw_requests[2])
    assert _additions(second) == [(1, ["t5", "t6"]), (4, ["t8", "t2"])]  # precondition: there is something to replay
    assert third["messages"][: len(second["messages"])] == second["messages"]  # the same, in the same places
    assert third["tools"] == second["tools"]
    assert third["system"] == second["system"]


async def test_a_conversation_from_before_the_records_continues_with_its_old_messages_unchanged(
    deferred_settings, session_manager, cost_tracker
):
    """Stored under the old code: no record on any message and no tool list."""
    await _onboarded(session_manager)
    session = await session_manager.get_or_create("user1", "test")
    await session_manager.add_messages(
        session,
        [
            LLMMessage(role=MessageRole.USER, content="old question"),
            LLMMessage(role=MessageRole.ASSISTANT, content="old"),
        ],
    )
    await session_manager.evict("test:user1")
    assert "tool_list" not in (await session_manager.get_or_create("user1", "test")).metadata  # precondition
    llm = ScriptedAnthropic(deferred_settings, _replies(1))
    async with llm:
        await _turns(_agent(deferred_settings, llm, session_manager, cost_tracker), "alpha")

    [request] = llm.requests
    assert request["messages"][:2] == [
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old"},
    ]
    assert _additions(request) == [(3, ["t5", "t6"])]  # the new turn's own picks, nothing else
    assert _declared(request) == NAMES


@pytest.mark.parametrize("streaming", [False, True], ids=["handle_message", "handle_message_stream"])
async def test_a_chat_turn_declares_tools_deferred_whichever_way_it_is_answered(
    deferred_settings, session_manager, cost_tracker, streaming
):
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, _replies(1))
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker)
        if streaming:
            [c async for c in agent.handle_message_stream("user1", "test", "alpha", memory=False)]
        else:
            await _turns(agent, "alpha")

    [request] = llm.requests
    assert _declared(request) == NAMES
    assert _additions(request) == [(1, ["t5", "t6"])]
    assert BETA in _betas(llm, 0)
    assert "google__" in _system(request)


@pytest.mark.parametrize("streaming", [False, True], ids=["handle_message", "handle_message_stream"])
async def test_a_skill_loaded_mid_turn_changes_neither_the_declared_tools_nor_the_system_prompt(
    deferred_settings, session_manager, cost_tracker, streaming
):
    """What slice 7 owes the skill slice: no request after a skill load differs in `tools` or `system`.
    The skill's tools are not surfaced yet (that is the skill slice's)."""
    settings = deferred_settings.model_copy(update={"tool_selection_default": [DEFAULT_TOOL, "load_skill"]})
    await _onboarded(session_manager)
    registry = _registry([*NAMES, "load_skill"])

    async def load_skill(name: str = "") -> str:
        return "Planning skill: use the gamma tools"

    registry.register(name="load_skill", description="Load a skill", handler=load_skill)
    replies = [([tool_use("toolu_1", "load_skill", {"name": "planning"})], "tool_use"), *_replies(1)]
    llm = ScriptedAnthropic(settings, replies)
    async with llm:
        agent = _agent(settings, llm, session_manager, cost_tracker, registry=registry)
        if streaming:
            [c async for c in agent.handle_message_stream("user1", "test", "alpha", memory=False)]
        else:
            await _turns(agent, "alpha")

    before, after = llm.requests
    assert len(llm.requests) == 2  # precondition: the loop made a second request, after the skill loaded
    session = await session_manager.get_or_create("user1", "test")
    assert "t9" in json.loads(session.metadata["tool_list"])  # precondition: the skill's ranking did reach the list
    assert _raw_tools(llm, 0) == _raw_tools(llm, 1)
    assert json.dumps(before["system"]) == json.dumps(after["system"])
    assert _roles(after) == ["user", "system", "assistant", "user"]
    assert _additions(after) == [
        (1, ["t5"])
    ]  # the fresh list holds t5 beside the defaults; the skill's t9 is not named


@pytest.mark.parametrize("hinted", [True, False], ids=["google tool allowed", "google tool not allowed"])
async def test_a_headless_run_declares_its_allowed_tools_deferred_and_builds_its_prompt_from_them(
    deferred_settings, session_manager, cost_tracker, hinted
):
    allowed = [*TOOLS, MEMORY_TOOL, *([UNSELECTED] if hinted else [])]  # above the cap either way
    llm = ScriptedAnthropic(deferred_settings, _replies(1))
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker)
        await agent.run_headless("alpha", user_id="user1", channel="scheduled", allowed_tools=allowed)

    [request] = llm.requests
    assert _declared(request) == allowed
    assert _deferred(request) == [n for n in allowed if n not in (DEFAULT_TOOL, MEMORY_TOOL)]
    assert _roles(request) == ["user", "system"]
    assert _additions(request) == [(1, ["t5", "t6"])]
    assert BETA in _betas(llm, 0)
    # the prompt advertises every tool the run may use, picked or not, and none it may not
    assert ("google__" in _system(request)) is hinted


async def test_a_voice_turn_on_sonnet_5_5_keeps_its_own_tools_in_list_mode(
    deferred_settings, session_manager, cost_tracker
):
    from pincer.voice.voice_tools import filter_voice_tools

    llm = ScriptedAnthropic(deferred_settings, _replies(1))
    registry = _registry([*(f"app__{i}" for i in range(10)), MEMORY_TOOL, UNSELECTED, "shell_exec"])
    voice_names = [s["name"] for s in filter_voice_tools(registry.get_schemas())]
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker, registry=registry)
        [c async for c in agent.stream_voice_turn("user1", "voice", "alpha", session_key="voice:call-1")]

    [request] = llm.requests
    assert len(voice_names) > deferred_settings.tool_selection_max  # precondition: a chat turn would be deferred
    assert _declared(request) == voice_names
    assert _deferred(request) == []
    assert "system" not in _roles(request)
    assert BETA not in _betas(llm, 0)


async def test_the_openai_wire_writes_the_record_and_sends_the_list(session_manager, cost_tracker, settings):
    from openai_wire import ScriptedOpenAI, chat_completions_settings

    openai_settings = chat_completions_settings(settings).model_copy(
        update={"tool_selection_max": 7, "tool_selection_headroom": 3, "tool_selection_default": [DEFAULT_TOOL]}
    )
    await _onboarded(session_manager)
    llm = ScriptedOpenAI(openai_settings, ["Reply 1"], model="gpt-4o")
    agent = Agent(openai_settings, llm.provider, session_manager, cost_tracker, _registry())
    agent.tool_selector = ToolSelector(cast("Any", Manager([MEMORY_TOOL])), openai_settings)

    await agent.handle_message("user1", "test", "alpha", memory=False)

    [request] = llm.requests
    assert [t["function"]["name"] for t in request["tools"]] == [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL]  # the list
    assert "tool_addition" not in json.dumps(request)
    await session_manager.evict("test:user1")
    session = await session_manager.get_or_create("user1", "test")
    assert [m.tool_additions for m in session.messages if m.role == MessageRole.USER] == [["t5", "t6"]]


async def test_a_provider_double_that_answers_with_a_mock_is_not_taken_for_one_that_defers(
    deferred_settings, session_manager, cost_tracker
):
    from unittest.mock import AsyncMock

    from pincer.llm.base import BaseLLMProvider, LLMResponse

    await _onboarded(session_manager)
    llm = AsyncMock(spec=BaseLLMProvider)
    llm.complete.return_value = LLMResponse(content="ok", model="claude-x", provider="anthropic")
    assert llm.defers_tools() is not True  # precondition: the double's answer is a (truthy) mock, not a bool
    agent = Agent(deferred_settings, llm, session_manager, cost_tracker, _registry())
    agent.tool_selector = ToolSelector(cast("Any", Manager([MEMORY_TOOL])), deferred_settings)

    await _turns(agent, "alpha")

    assert "tool_plan" not in llm.complete.call_args.kwargs
    assert [t["name"] for t in llm.complete.call_args.kwargs["tools"]] == [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL]
