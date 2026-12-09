"""Tool selection on the Anthropic wire: an Anthropic-only deployment above the cap sends each conversation
its own append-only tool list, as OpenAI-wire conversations do (initiative sdk-upgrade-deferred-tools, slice 6)."""

from __future__ import annotations

import json
from typing import Any, cast

import pytest
from anthropic_sse import ScriptedAnthropic, text, tool_use
from tool_index_fakes import TOOLS, Manager

from pincer.core.agent import Agent
from pincer.tools.registry import ToolRegistry
from pincer.tools.selection import ToolSelector

DEFAULT_TOOL = "t0"
MEMORY_TOOL = "sqlite_vec_memory__store"
UNSELECTED = "google__get_message"  # a tool whose presence adds a hint to the system prompt


@pytest.fixture
def capped_settings(settings):
    """Anthropic only; seven tools at most, three of them kept free: a fresh selection sends four."""
    assert settings.default_provider == "anthropic"
    assert settings.fallback_providers == []
    return settings.model_copy(
        update={"tool_selection_max": 7, "tool_selection_headroom": 3, "tool_selection_default": [DEFAULT_TOOL]}
    )


def _registry(names: list[str] | None = None) -> ToolRegistry:
    """Twelve tools: ten plain ones, a memory-server tool and a google tool (or `names`)."""
    registry = ToolRegistry()
    for name in names or [*TOOLS, MEMORY_TOOL, UNSELECTED]:

        async def handler() -> str:
            return "ok"

        registry.register(name=name, description=f"{name} tool", handler=handler)
    return registry


def _agent(
    settings,
    llm: ScriptedAnthropic,
    session_manager,
    cost_tracker,
    *,
    selector: bool = True,
    registry: ToolRegistry | None = None,
) -> Agent:
    agent = Agent(settings, llm.provider, session_manager, cost_tracker, registry or _registry())
    if selector:
        agent.tool_selector = ToolSelector(cast("Any", Manager([MEMORY_TOOL])), settings)
    return agent


def _sent(request: dict[str, Any]) -> list[str]:
    return [t["name"] for t in request["tools"]]


def _system(request: dict[str, Any]) -> str:
    return "".join(block["text"] for block in request["system"])


async def test_a_conversation_gets_its_own_tool_list_that_only_grows(capped_settings, session_manager, cost_tracker):
    await session_manager.onboarding.complete("user1", "test", now=1.0)
    llm = ScriptedAnthropic(capped_settings, [([text("Reply 1")], "end_turn"), ([text("Reply 2")], "end_turn")])
    agent = _agent(capped_settings, llm, session_manager, cost_tracker)
    async with llm:
        await agent.handle_message("user1", "test", "alpha", memory=False)
        await agent.handle_message("user1", "test", "beta", memory=False)

    first, second = (_sent(r) for r in llm.requests)
    # the default tool, every memory-server tool, then what ranked first: 7 - 3 tools in registry order
    assert first == [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL]
    assert second == [*first, "t8", "t2"]  # the earlier list unchanged, the newly ranked tools after it
    for request in llm.requests:
        assert "google__" not in _system(request)  # the hints follow the tools sent


def _replies(count: int) -> list[Any]:
    return [([text(f"Reply {n}")], "end_turn") for n in range(1, count + 1)]


async def _stored_list(session_manager) -> list[str]:
    session = await session_manager.get_or_create("user1", "test")
    return json.loads(session.metadata["tool_list"])


async def test_a_stored_conversation_without_a_tool_list_selects_fresh_on_its_next_turn(
    capped_settings, session_manager, cost_tracker
):
    """Anthropic conversations before this change kept no list: the next turn loads, selects, stores, answers."""
    await session_manager.onboarding.complete("user1", "test", now=1.0)
    llm = ScriptedAnthropic(capped_settings, _replies(2))
    async with llm:
        before = _agent(capped_settings, llm, session_manager, cost_tracker, selector=False)
        await before.handle_message("user1", "test", "alpha", memory=False)
        stored = await session_manager.get_or_create("user1", "test")
        assert "tool_list" not in stored.metadata  # precondition: a conversation as the old code left it
        await session_manager.evict("test:user1")

        now = _agent(capped_settings, llm, session_manager, cost_tracker)
        response = await now.handle_message("user1", "test", "beta", memory=False)

    old_request, new_request = (_sent(r) for r in llm.requests)
    assert len(old_request) == 12  # precondition: the old turn sent every tool
    assert response.text == "Reply 2"
    assert new_request == [DEFAULT_TOOL, "t2", "t8", MEMORY_TOOL]  # fresh, ranked on the new turn, registry order
    assert await _stored_list(session_manager) == new_request


async def test_a_stored_list_of_removed_tools_selects_fresh(capped_settings, session_manager, cost_tracker):
    await session_manager.onboarding.complete("user1", "test", now=1.0)
    session = await session_manager.get_or_create("user1", "test")
    session.metadata["tool_list"] = json.dumps(["slack__gone", "slack__also_gone"])
    llm = ScriptedAnthropic(capped_settings, _replies(1))
    async with llm:
        await _agent(capped_settings, llm, session_manager, cost_tracker).handle_message(
            "user1", "test", "alpha", memory=False
        )

    [request] = (_sent(r) for r in llm.requests)
    assert request == [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL]
    assert await _stored_list(session_manager) == request


async def test_a_registry_at_the_cap_sends_every_tool_and_keeps_no_list(capped_settings, session_manager, cost_tracker):
    await session_manager.onboarding.complete("user1", "test", now=1.0)
    names = [*TOOLS[:6], MEMORY_TOOL]  # seven: at the cap, not above it
    llm = ScriptedAnthropic(capped_settings, _replies(2))
    async with llm:
        agent = _agent(capped_settings, llm, session_manager, cost_tracker, registry=_registry(names))
        await agent.handle_message("user1", "test", "alpha", memory=False)
        await agent.handle_message("user1", "test", "beta", memory=False)

    assert [_sent(r) for r in llm.requests] == [names, names]
    session = await session_manager.get_or_create("user1", "test")
    assert "tool_list" not in session.metadata


async def test_without_a_selector_every_tool_is_sent(capped_settings, session_manager, cost_tracker):
    await session_manager.onboarding.complete("user1", "test", now=1.0)
    llm = ScriptedAnthropic(capped_settings, _replies(1))
    async with llm:
        agent = _agent(capped_settings, llm, session_manager, cost_tracker, selector=False)
        await agent.handle_message("user1", "test", "alpha", memory=False)

    [request] = llm.requests
    assert _sent(request) == [*TOOLS, MEMORY_TOOL, UNSELECTED]
    session = await session_manager.get_or_create("user1", "test")
    assert "tool_list" not in session.metadata


@pytest.mark.parametrize("streaming", [False, True], ids=["handle_message", "handle_message_stream"])
async def test_a_skill_loaded_mid_turn_appends_its_tools_to_the_list(
    capped_settings, session_manager, cost_tracker, streaming
):
    await session_manager.onboarding.complete("user1", "test", now=1.0)
    registry = _registry([*TOOLS, MEMORY_TOOL, UNSELECTED, "load_skill"])

    async def load_skill(name: str = "") -> str:
        return "Planning skill: use the gamma tools"

    registry.register(name="load_skill", description="Load a skill", handler=load_skill)
    replies = [([tool_use("toolu_1", "load_skill", {"name": "planning"})], "tool_use"), *_replies(1)]
    llm = ScriptedAnthropic(capped_settings, replies)
    async with llm:
        agent = _agent(capped_settings, llm, session_manager, cost_tracker, registry=registry)
        if streaming:
            [c async for c in agent.handle_message_stream("user1", "test", "alpha", memory=False)]
        else:
            await agent.handle_message("user1", "test", "alpha", memory=False)

    before, after = (_sent(r) for r in llm.requests)
    assert before == [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL]
    # the tool just called, then the skill's ranked tools, after what the turn already had
    assert after == [*before, "load_skill", "t9", "t3"]
    assert await _stored_list(session_manager) == after


async def test_a_headless_run_above_the_cap_sends_the_trimmed_list(capped_settings, session_manager, cost_tracker):
    llm = ScriptedAnthropic(capped_settings, _replies(1))
    async with llm:
        agent = _agent(capped_settings, llm, session_manager, cost_tracker)
        await agent.run_headless("alpha", user_id="user1", channel="scheduled")

    [request] = (_sent(r) for r in llm.requests)
    assert request == [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL]  # 7 - 3, not the registry's 12


async def test_a_voice_turn_keeps_its_own_tool_filter_and_never_asks_the_selector(
    capped_settings, session_manager, cost_tracker
):
    from pincer.voice.voice_tools import filter_voice_tools

    class Recording(ToolSelector):
        asked = 0

        async def select(self, *args: Any, **kwargs: Any) -> Any:
            Recording.asked += 1
            return await super().select(*args, **kwargs)

    llm = ScriptedAnthropic(capped_settings, _replies(1))
    registry = _registry([*(f"app__{i}" for i in range(10)), MEMORY_TOOL, UNSELECTED, "shell_exec"])
    voice_names = [s["name"] for s in filter_voice_tools(registry.get_schemas())]
    async with llm:
        agent = _agent(capped_settings, llm, session_manager, cost_tracker, registry=registry)
        agent.tool_selector = Recording(cast("Any", Manager([MEMORY_TOOL])), capped_settings)
        [c async for c in agent.stream_voice_turn("user1", "voice", "alpha", session_key="voice:call-1")]

    [request] = llm.requests
    assert len(voice_names) > capped_settings.tool_selection_max  # precondition: the selector would trim these
    assert "shell_exec" not in voice_names  # precondition: the voice filter does cut something
    assert _sent(request) == voice_names
    assert Recording.asked == 0
