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
    """The fourth turn ranks what the first surfaced; the list was selected afresh in between (the second turn
    filled it: seven of seven, with a headroom of two)."""
    settings = deferred_settings.model_copy(update={"tool_selection_headroom": 2})
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(settings, _replies(4))
    async with llm:
        await _turns(_agent(settings, llm, session_manager, cost_tracker), "alpha", "beta", "gamma", "alpha")

    requests = llm.requests
    assert [_additions(r) for r in requests][2] == [(1, ["t1", "t5", "t6"]), (4, ["t8", "t2"]), (7, ["t3", "t9"])]
    session = await session_manager.get_or_create("user1", "test")
    assert json.loads(session.metadata["tool_list"]) == [DEFAULT_TOOL, "t1", "t3", "t9", MEMORY_TOOL, "t5", "t6"]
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
async def test_a_skill_loaded_mid_turn_surfaces_its_tools_after_the_tool_result_and_changes_neither_tools_nor_prompt(
    deferred_settings, session_manager, cost_tracker, streaming
):
    """The request after a skill load carries an addition directly after the tool result, naming the tools the skill
    ranked; no request after it differs in `tools` or `system`."""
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
    assert _roles(after) == ["user", "system", "assistant", "user", "system"]
    assert _additions(after) == [(1, ["t5"]), (4, ["t9", "t3"])]  # the skill's ranking, after the tool result


SKILL_TEXT = "Planning skill: use the gamma tools"  # the fake index ranks t9, t3 for it
ERROR_TEXT = "Error: no skill named planning"  # how `load_skill` reports a failed load (a normal result)


def _skill_settings(settings):
    return settings.model_copy(update={"tool_selection_default": [DEFAULT_TOOL, "load_skill"]})


def _skill_registry(skill_text: str = SKILL_TEXT) -> ToolRegistry:
    registry = _registry([*NAMES, "load_skill"])

    async def load_skill(name: str = "") -> str:
        return skill_text

    registry.register(name="load_skill", description="Load a skill", handler=load_skill)
    return registry


def _load(*, also: str | None = None) -> tuple[list[dict[str, Any]], str]:
    """A reply that loads the skill, and with it one more tool call when `also` names a tool."""
    calls = [tool_use("toolu_1", "load_skill", {"name": "planning"})]
    if also is not None:
        calls.append(tool_use("toolu_2", also, {}))
    return calls, "tool_use"


async def _skill_turn(
    settings, session_manager, cost_tracker, *, replies: list[Any], words: tuple[str, ...] = ("alpha",), registry=None
) -> ScriptedAnthropic:
    settings = _skill_settings(settings)
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(settings, replies)
    async with llm:
        agent = _agent(settings, llm, session_manager, cost_tracker, registry=registry or _skill_registry())
        await _turns(agent, *words)
    return llm


async def _stored_results(session_manager) -> list[LLMMessage]:
    session = await session_manager.get_or_create("user1", "test")
    return [m for m in session.messages if m.role == MessageRole.TOOL_RESULT]


async def test_a_headless_skill_load_surfaces_its_tools_after_the_tool_result(
    deferred_settings, session_manager, cost_tracker
):
    settings = _skill_settings(deferred_settings)
    allowed = [*TOOLS, MEMORY_TOOL, "load_skill"]
    llm = ScriptedAnthropic(settings, [_load(), *_replies(1)])
    async with llm:
        agent = _agent(settings, llm, session_manager, cost_tracker, registry=_skill_registry())
        await agent.run_headless("alpha", user_id="user1", channel="scheduled", allowed_tools=allowed)

    before, after = llm.requests
    assert len(llm.requests) == 2  # precondition: a second request followed the load
    assert _raw_tools(llm, 0) == _raw_tools(llm, 1)
    assert json.dumps(before["system"]) == json.dumps(after["system"])
    assert _roles(after) == ["user", "system", "assistant", "user", "system"]
    # a run selects afresh (no kept list): the head takes three of the four slots, so one ranked tool fits
    assert _additions(after)[-1] == (4, ["t9"])


async def test_the_skill_s_tools_stay_where_they_were_surfaced_after_a_restart(
    deferred_settings, session_manager, cost_tracker
):
    settings = _skill_settings(deferred_settings)
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(settings, [_load(), *_replies(2)])
    async with llm:
        agent = _agent(settings, llm, session_manager, cost_tracker, registry=_skill_registry())
        await _turns(agent, "alpha")
        await session_manager.evict("test:user1")  # a restart: the session is read from the store
        await _turns(agent, "beta")

    second, third = json.loads(llm.raw_requests[1]), json.loads(llm.raw_requests[2])
    assert _additions(second)[-1] == (4, ["t9", "t3"])  # precondition: there is something to replay
    assert third["messages"][: len(second["messages"])] == second["messages"]
    assert third["tools"] == second["tools"]
    assert third["system"] == second["system"]
    [result] = await _stored_results(session_manager)
    assert result.tool_additions == ["t9", "t3"]  # the record sits on the tool result's row


async def test_the_next_turn_does_not_surface_the_skill_s_tools_again(deferred_settings, session_manager, cost_tracker):
    llm = await _skill_turn(
        deferred_settings, session_manager, cost_tracker, replies=[_load(), *_replies(2)], words=("alpha", "gamma")
    )

    session = await session_manager.get_or_create("user1", "test")
    assert {"t9", "t3"} <= set(json.loads(session.metadata["tool_list"]))  # precondition: they are in the list
    third = llm.requests[2]
    assert _roles(third)[-1] == "user"  # the second turn's user message
    assert _additions(third) == _additions(llm.requests[1])  # nothing added after it


async def test_a_step_with_two_tool_calls_gets_one_addition_after_the_merged_results(
    deferred_settings, session_manager, cost_tracker
):
    llm = await _skill_turn(
        deferred_settings, session_manager, cost_tracker, replies=[_load(also=DEFAULT_TOOL), *_replies(1)]
    )

    after = llm.requests[1]
    assert _roles(after) == ["user", "system", "assistant", "user", "system"]
    assert [b["type"] for b in after["messages"][3]["content"]] == ["tool_result", "tool_result"]  # one merged message
    assert _additions(after)[-1] == (4, ["t9", "t3"])
    skill_result, other_result = await _stored_results(session_manager)
    assert (skill_result.tool_additions, other_result.tool_additions) == ([], ["t9", "t3"])  # on the last of the step


async def test_a_skill_whose_tools_the_conversation_already_holds_adds_nothing(
    deferred_settings, session_manager, cost_tracker
):
    """Turn four loads a skill that ranks the beta tools: the list grows by them (turn three's fresh list had dropped
    them), but turn two surfaced them already, and they stay surfaced."""
    settings = _skill_settings(deferred_settings).model_copy(
        update={"tool_selection_headroom": 2}
    )  # the list is full when turn three ranks
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(settings, [*_replies(3), _load(), *_replies(1)])
    async with llm:
        agent = _agent(settings, llm, session_manager, cost_tracker, registry=_skill_registry("Skill: the beta tools"))
        await _turns(agent, "alpha", "beta", "gamma")
        session = await session_manager.get_or_create("user1", "test")
        assert "t8" not in json.loads(session.metadata["tool_list"])  # precondition: the list lacks them now
        await _turns(agent, "gamma")

    session = await session_manager.get_or_create("user1", "test")
    assert "t8" in json.loads(session.metadata["tool_list"])  # precondition: the skill's ranking reached the list
    request = llm.requests[4]  # the request after the skill's tool result
    assert _roles(request)[-1] == "user"
    assert _additions(request) == _additions(llm.requests[3])  # no addition after the tool result
    assert all(not r.tool_additions for r in await _stored_results(session_manager))


@pytest.mark.parametrize("loaded", [True, False], ids=["skill loaded", "load failed"])
async def test_only_a_skill_that_loaded_surfaces_tools(deferred_settings, session_manager, cost_tracker, loaded):
    registry = _skill_registry(SKILL_TEXT if loaded else ERROR_TEXT)
    llm = await _skill_turn(
        deferred_settings, session_manager, cost_tracker, replies=[_load(), *_replies(1)], registry=registry
    )

    after = llm.requests[1]
    assert len(llm.requests) == 2  # precondition: the loop went on to a second request either way
    expected = ["user", "system", "assistant", "user"] + (["system"] if loaded else [])
    assert _roles(after) == expected
    assert bool((await _stored_results(session_manager))[0].tool_additions) is loaded


async def test_in_list_mode_a_skill_load_appends_to_the_list_and_surfaces_nothing(
    deferred_settings, session_manager, cost_tracker
):
    settings = deferred_settings.model_copy(update={"anthropic_model": "claude-sonnet-5"})
    llm = await _skill_turn(settings, session_manager, cost_tracker, replies=[_load(), *_replies(1)])

    before, after = llm.requests
    assert "t9" in _declared(after) and "t9" not in _declared(before)  # the list grew, as in slice 6
    assert _roles(after) == ["user", "assistant", "user"]
    assert BETA not in _betas(llm, 1)
    assert all(not r.tool_additions for r in await _stored_results(session_manager))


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


# ── an endpoint that rejects the beta (slice 9): the conversation goes on with its list ──────────────────────────


def _reject_beta():
    from anthropic_sse import Reject

    return Reject(400, f"Unexpected value(s) `{BETA}` for the `anthropic-beta` header. Please consult our docs.")


@pytest.mark.parametrize("streaming", [False, True], ids=["handle_message", "handle_message_stream"])
async def test_a_conversation_that_started_deferred_continues_in_list_mode_when_the_endpoint_rejects_the_beta(
    deferred_settings, session_manager, cost_tracker, streaming
):
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, [_reject_beta(), *_replies(2)])
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker)
        for words in ("alpha", "beta"):
            if streaming:
                [c async for c in agent.handle_message_stream("user1", "test", words, memory=False)]
            else:
                await _turns(agent, words)

    rejected, retry, second = llm.requests
    assert BETA in _betas(llm, 0) and _declared(rejected) == NAMES  # precondition: the first try was deferred
    assert _roles(rejected) == ["user", "system"]
    # the retry of the same turn and the next turn send the conversation's list, appended to, and no addition
    assert _declared(retry) == [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL]
    assert _declared(second) == [*_declared(retry), "t8", "t2"]
    assert _deferred(retry) == _deferred(second) == []
    assert _roles(retry) == ["user"] and _roles(second) == ["user", "assistant", "user"]
    assert BETA not in _betas(llm, 1) and BETA not in _betas(llm, 2)
    assert "defer_loading" not in llm.raw_requests[1] + llm.raw_requests[2]
    # the next turn's prompt follows the tools it sends again, not the whole registry
    assert "google__" in _system(rejected) and "google__" not in _system(second)
    session = await session_manager.get_or_create("user1", "test")
    assert [m.tool_additions for m in session.messages if m.role == MessageRole.USER] == [["t5", "t6"], ["t8", "t2"]]


async def test_a_skill_loaded_in_the_turn_that_fell_back_adds_its_tools_to_the_list(
    deferred_settings, session_manager, cost_tracker
):
    replies = [_reject_beta(), _load(), *_replies(1)]
    llm = await _skill_turn(deferred_settings, session_manager, cost_tracker, replies=replies)

    rejected, retry, after = llm.requests
    assert _roles(rejected) == ["user", "system"] and BETA in _betas(llm, 0)  # precondition: deferred first
    assert _roles(retry) == ["user"]
    assert _declared(after)[: len(_declared(retry))] == _declared(retry)
    assert {"t9", "t3"} <= set(_declared(after)) - set(_declared(retry))  # the skill's tools joined the list
    assert "system" not in _roles(after) and BETA not in _betas(llm, 2)


# ── a request retried after a history cut (review fix B3) ────────────────────────────────────────────────────

TOO_LONG = "prompt is too long: 250000 tokens > 200000 maximum"


async def _say(agent: Agent, words: str, streaming: bool) -> None:
    if streaming:
        [c async for c in agent.handle_message_stream("user1", "test", words, memory=False)]
    else:
        await _turns(agent, words)


@pytest.mark.parametrize("streaming", [False, True], ids=["handle_message", "handle_message_stream"])
async def test_the_request_retried_after_a_cut_surfaces_the_tools_the_cut_turn_had_surfaced(
    deferred_settings, session_manager, cost_tracker, streaming
):
    from anthropic_sse import Reject

    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, [*_replies(1), Reject(400, TOO_LONG), *_replies(2)])
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker)
        await _say(agent, "alpha", streaming)  # surfaces t5, t6 on its user message
        await _say(agent, "beta", streaming)  # ranks t8, t2; its first request is too long, the cut drops turn 1
        await _say(agent, "beta", streaming)  # nothing new

    first, rejected, retry, third = llm.requests
    assert _additions(first) == [(1, ["t5", "t6"])]  # precondition: the tools turn 1 surfaced
    assert _additions(rejected) == [(1, ["t5", "t6"]), (4, ["t8", "t2"])]  # precondition: both turns were sent
    assert _roles(retry) == ["user", "system"]  # precondition: the cut dropped turn 1
    # the cut turn's tools are in the retry, after the turn's own, in one addition
    assert _additions(retry) == [(1, ["t8", "t2", "t5", "t6"])]
    assert _declared(retry) == NAMES
    # and the next turn has them in place, once, with nothing new to add
    assert _additions(third) == [(1, ["t8", "t2", "t5", "t6"])]
    assert _roles(third) == ["user", "system", "assistant", "user"]


async def test_the_retry_after_a_cut_does_not_surface_again_what_the_kept_turns_still_hold(
    deferred_settings, session_manager, cost_tracker
):
    from anthropic_sse import Reject

    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, [*_replies(2), Reject(400, TOO_LONG), *_replies(1)])
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker)
        await _turns(agent, "alpha", "beta", "alpha again")  # turn 3 picks nothing new; its first request is too long

    *_, rejected, retry = llm.requests
    assert _additions(rejected) == [(1, ["t5", "t6"]), (4, ["t8", "t2"])]  # precondition: turn 3 adds nothing
    assert _roles(retry) == ["user", "system", "assistant", "user", "system"]  # precondition: turn 1 is gone
    # turn 2's tools stay where they are; turn 3, which had no record, gains turn 1's and nothing else
    assert _additions(retry) == [(1, ["t8", "t2"]), (4, ["t5", "t6"])]


# ── no tool declared normally (review fix B5): list mode ─────────────────────────────────────────────────────


NO_CORE = [n for n in NAMES if n not in (DEFAULT_TOOL, MEMORY_TOOL)]  # above the cap (10 tools), no default, no memory


class _ConnectsDuringSelection(ToolSelector):
    """A selector that cannot rank at the start of a turn and can once the turn has selected its tools (the memory
    server connected while the ranking was awaited)."""

    def __init__(self, settings) -> None:
        super().__init__(cast("Any", Manager([MEMORY_TOOL])), settings, unranked_ok=False)
        self.connected = False

    def applies(self, schemas: list[dict[str, Any]]) -> bool:
        return len(schemas) > self._settings.tool_selection_max and self.connected

    async def select(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        try:
            return await super().select(*args, **kwargs)
        finally:
            self.connected = True


async def test_a_selector_that_starts_applying_during_a_turn_leaves_that_turn_whole_and_defers_the_next(
    deferred_settings, session_manager, cost_tracker
):
    """The turn decides once whether selection applies: the tools it sends and the record of what was surfaced
    must agree, or a turn that sent every tool untrimmed would also surface them all in additions."""
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, _replies(2))
    async with llm:
        agent = Agent(deferred_settings, llm.provider, session_manager, cost_tracker, _registry())
        agent.tool_selector = _ConnectsDuringSelection(deferred_settings)
        await _turns(agent, "alpha", "beta")

    first, second = llm.requests
    assert _declared(first) == sorted(NAMES, key=NAMES.index)  # the whole registry, as a list
    assert _deferred(first) == []
    assert "system" not in _roles(first)  # no addition: nothing was recorded as surfaced
    assert BETA not in _betas(llm, 0)
    assert _deferred(second) != []  # from the next turn the conversation is selected and deferred
    assert BETA in _betas(llm, 1)


def _assert_list_mode(llm: ScriptedAnthropic) -> None:
    [request] = llm.requests
    assert len(_declared(request)) == 4  # a fresh list: the cap less the headroom
    assert _deferred(request) == []
    assert "system" not in _roles(request)
    assert BETA not in _betas(llm, 0)
    assert "defer_loading" not in llm.raw_requests[0]
    assert "google__" not in _system(request)  # the prompt follows the tools sent, not the registry


async def test_a_chat_turn_whose_registry_holds_no_core_tool_sends_its_list_not_deferred_tools(
    deferred_settings, session_manager, cost_tracker
):
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, _replies(1))
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker, registry=_registry(NO_CORE))
        assert agent.tool_selector is not None
        assert agent.tool_selector.core(agent.tool_registry.get_schemas()) == []  # precondition
        await _turns(agent, "alpha")

    _assert_list_mode(llm)


async def test_a_headless_run_whose_allowed_tools_hold_no_core_tool_sends_its_list_not_deferred_tools(
    deferred_settings, session_manager, cost_tracker
):
    llm = ScriptedAnthropic(deferred_settings, _replies(1))
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker)
        await agent.run_headless("alpha", user_id="user1", channel="scheduled", allowed_tools=NO_CORE)

    _assert_list_mode(llm)


# ── a record on a message the proactive repair removes (PR #487 review) ──────────────────────────────────────


@pytest.mark.parametrize("streaming", [False, True], ids=["handle_message", "handle_message_stream"])
async def test_a_tool_surfaced_only_by_a_message_the_repair_removes_is_surfaced_again_in_the_turn(
    deferred_settings, session_manager, cost_tracker, streaming
):
    """An identity merge can leave a tool result whose call is in another session: the repair that runs before
    the turn's first request strips it, and the record it carried (a skill load's tools) goes with it."""
    await _onboarded(session_manager)
    session = await session_manager.get_or_create("user1", "test")
    await session_manager.add_messages(
        session,
        [
            LLMMessage(role=MessageRole.USER, content="earlier"),
            LLMMessage(role=MessageRole.ASSISTANT, content="Reply 0"),
            LLMMessage(role=MessageRole.TOOL_RESULT, content="ok", tool_call_id="gone", tool_additions=["t3", "t9"]),
        ],
    )
    llm = ScriptedAnthropic(deferred_settings, _replies(1))
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker)
        await _say(agent, "gamma", streaming)  # ranks t9, t3

    [request] = llm.requests
    assert _roles(request)[:3] == ["user", "assistant", "user"]  # precondition: the orphan result is gone
    assert _additions(request) == [(3, ["t3", "t9"])]
    assert _declared(request) == NAMES


@pytest.mark.parametrize("streaming", [False, True], ids=["handle_message", "handle_message_stream"])
async def test_a_skill_load_whose_result_the_loop_s_repair_removes_is_surfaced_again_in_the_turn(
    deferred_settings, session_manager, cost_tracker, streaming
):
    """A compatible endpoint answers with one id twice. The skill load's record goes on the step's last result;
    the repair at the top of the next iteration keeps only the first result for the repeated id, and the record
    goes with the stripped one: the request that follows must still surface the skill's tools."""
    settings = _skill_settings(deferred_settings)
    await _onboarded(session_manager)
    duplicated = ([tool_use("dup", "t1", {}), tool_use("dup", "load_skill", {"name": "planning"})], "tool_use")
    llm = ScriptedAnthropic(settings, [duplicated, *_replies(1)])
    async with llm:
        agent = _agent(settings, llm, session_manager, cost_tracker, registry=_skill_registry())
        await _say(agent, "alpha", streaming)

    first, after = llm.requests
    assert _roles(first) == ["user", "system"]  # precondition: the turn surfaced its own picks
    assert [b["type"] for b in after["messages"][-1]["content"]] == ["tool_result"]  # precondition: one result kept
    # the skill's tools (and t1, which the step called) on the user message that survives, after the turn's own
    assert _additions(after) == [(1, ["t5", "t1", "t9", "t3"])]
    session = await session_manager.get_or_create("user1", "test")
    skill_results = [m for m in session.messages if m.role == MessageRole.TOOL_RESULT]
    assert [m.tool_additions for m in skill_results] == [[]]  # precondition: the carrying result was stripped


# ── the turn's decision whether selection applies holds across a skill load (PR #487 review) ─────────────────


class _ConnectsOnCommand(ToolSelector):
    """A selector that cannot rank until `connected` is set (the memory server connecting in the middle of a turn)."""

    def __init__(self, settings) -> None:
        super().__init__(cast("Any", Manager([MEMORY_TOOL])), settings, unranked_ok=False)
        self.connected = False

    def applies(self, schemas: list[dict[str, Any]]) -> bool:
        return len(schemas) > self._settings.tool_selection_max and self.connected


def _skill_that_connects_the_server(selector: _ConnectsOnCommand) -> ToolRegistry:
    registry = _registry([*NAMES, "load_skill"])

    async def load_skill(name: str = "") -> str:
        selector.connected = True  # the server comes up while the turn runs
        return SKILL_TEXT

    registry.register(name="load_skill", description="Load a skill", handler=load_skill)
    return registry


@pytest.mark.parametrize("streaming", [False, True], ids=["handle_message", "handle_message_stream"])
async def test_a_memory_server_that_connects_during_a_turn_does_not_trim_the_tools_at_its_skill_load(
    deferred_settings, session_manager, cost_tracker, streaming
):
    """The turn started untrimmed (nothing to rank with): the request after the skill load sends the same tools,
    not a fresh list of the cap less the headroom with the earlier tools gone."""
    settings = _skill_settings(deferred_settings)
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(settings, [_load(), *_replies(1)])
    async with llm:
        selector = _ConnectsOnCommand(settings)
        agent = Agent(settings, llm.provider, session_manager, cost_tracker, _registry())
        agent.tool_selector = selector
        agent._tools = _skill_that_connects_the_server(selector)
        await _say(agent, "alpha", streaming)

    first, second = llm.requests
    assert len(_declared(first)) == len(NAMES) + 1  # precondition: the whole registry went out
    assert _declared(second) == _declared(first)
    assert _deferred(second) == []
    session = await session_manager.get_or_create("user1", "test")
    assert "tool_list" not in session.metadata


async def test_a_memory_server_that_connects_during_a_headless_run_does_not_trim_the_tools_at_its_skill_load(
    deferred_settings, session_manager, cost_tracker
):
    settings = _skill_settings(deferred_settings)
    llm = ScriptedAnthropic(settings, [_load(), *_replies(1)])
    async with llm:
        selector = _ConnectsOnCommand(settings)
        agent = Agent(settings, llm.provider, session_manager, cost_tracker, _registry())
        agent.tool_selector = selector
        agent._tools = _skill_that_connects_the_server(selector)
        await agent.run_headless("alpha", user_id="user1", channel="scheduled", allowed_tools=[*NAMES, "load_skill"])

    first, second = llm.requests
    assert len(_declared(first)) == len(NAMES) + 1  # precondition: the whole allowed list went out
    assert _declared(second) == _declared(first)


# ── a tool registered in the middle of a turn (PR #487 review) ───────────────────────────────────────────────


@pytest.mark.parametrize("streaming", [False, True], ids=["handle_message", "handle_message_stream"])
async def test_a_tool_registered_during_a_turn_is_surfaced_by_the_next_turn_not_lost_at_the_skill_load(
    deferred_settings, session_manager, cost_tracker, monkeypatch, streaming
):
    """The turn declared the registry it started with; a skill load must not record, as surfaced, a tool that
    registered since and was never declared: the request would drop it from the addition, and every later turn
    would count it as given."""
    from tool_index_fakes import RANKING

    monkeypatch.setitem(RANKING, "gamma", ["w_new", "t9"])
    settings = _skill_settings(deferred_settings)
    await _onboarded(session_manager)
    registry = _registry([*NAMES, "load_skill"])

    async def w_new() -> str:
        return "ok"

    async def load_skill(name: str = "") -> str:
        registry.register(name="w_new", description="w_new tool", handler=w_new)  # an MCP server finished connecting
        return SKILL_TEXT

    registry.register(name="load_skill", description="Load a skill", handler=load_skill)
    llm = ScriptedAnthropic(settings, [_load(), *_replies(2)])
    async with llm:
        agent = _agent(settings, llm, session_manager, cost_tracker, registry=registry)
        await _say(agent, "alpha", streaming)
        await _say(agent, "gamma", streaming)

    during, after_load, next_turn = llm.requests
    assert "w_new" not in _declared(during) and "w_new" not in _declared(after_load)  # the turn's snapshot
    assert [r.tool_additions for r in await _stored_results(session_manager)] == [["t9"]]  # only what was sent
    # the next turn declares it and surfaces it, once, after its own user message
    assert "w_new" in _declared(next_turn)
    assert _additions(next_turn)[-1][1] == ["w_new"]
    assert _roles(next_turn)[-1] == "system"


async def test_find_tools_surfaces_what_it_reported_after_the_tool_result_in_deferred_mode(
    deferred_settings, session_manager, cost_tracker
):
    """Issue #490: find_tools is core (declared normally, outside the default list), and the tools it reports
    are surfaced right after its result; tools and system stay the same bytes."""
    from pincer.tools.builtin.find_tools import register_find_tools

    await _onboarded(session_manager)
    registry = _registry()
    replies = [([tool_use("toolu_1", "find_tools", {"query": "gamma"})], "tool_use"), *_replies(1)]
    llm = ScriptedAnthropic(deferred_settings, replies)
    async with llm:
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker, registry=registry)
        register_find_tools(registry, agent.tool_selector)
        await _turns(agent, "alpha")

    before, after = llm.requests
    assert "find_tools" in _declared(before) and "find_tools" not in _deferred(before)
    assert _raw_tools(llm, 0) == _raw_tools(llm, 1)
    assert json.dumps(before["system"]) == json.dumps(after["system"])
    position, surfaced = _additions(after)[-1]
    assert position == 4  # right after the find_tools result
    assert {"t9", "t3"} <= set(surfaced)  # what the index ranks for "gamma"
