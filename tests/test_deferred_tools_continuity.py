"""A deferred conversation keeps its tools across a compaction and a failover (initiative
sdk-upgrade-deferred-tools, slice 10).

The compaction asks the server about exactly the request the turn sent, so its request is the deferred one (the
same declared tools, system prompt and additions); the first request after a compaction surfaces what the
replaced messages had surfaced; the conversation's kept list is the same before and after. A failover sends the
kept list on the OpenAI wire, and a conversation built there reaches a deferred Claude endpoint with its
additions in place. The agent, the compactor and the router are real; the endpoints are scripted.
"""

from __future__ import annotations

import json
from typing import Any, cast

import pytest
from anthropic_sse import Reject, ScriptedAnthropic, compaction, text
from openai_wire import ScriptedOpenAI
from pydantic import SecretStr
from test_deferred_tools_agent import (
    BETA,
    DEFAULT_TOOL,
    MEMORY_TOOL,
    NAMES,
    SONNET,
    _additions,
    _betas,
    _declared,
    _deferred,
    _onboarded,
    _raw_tools,
    _registry,
    _roles,
    _system,
    _turns,
)
from tool_index_fakes import Manager

from pincer.core.agent import Agent
from pincer.core.compaction import Compactor, LastRequest, ServerCompaction, _chars, choose_cut
from pincer.llm.base import LLMMessage, MessageRole
from pincer.llm.capabilities import _BETA_FEATURES, COMPACTION_BETA, SWITCHES, Feature, endpoint_capabilities
from pincer.llm.router import LLMRouter
from pincer.tools.selection import ToolSelector

_SUMMARY = "SUMMARY-OF-THE-EARLIER-TALK"
_BLOCK = compaction(_SUMMARY, "SIG-compaction-10")
_COMPACTION_USAGE = {
    "input_tokens": 0,
    "output_tokens": 0,
    "iterations": [
        {
            "type": "compaction",
            "input_tokens": 144,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 5,
            "output_tokens": 276,
        }
    ],
}
_COMPACTED = ([_BLOCK], "compaction", _COMPACTION_USAGE)
LIMIT = 80_000
BIG = 100_000  # the cache reads a reply reports to put its prompt over the limit


@pytest.fixture
def deferred_settings(settings):
    """Anthropic only, on Sonnet 5.5; seven tools at most, three of them kept free: a fresh list holds four.
    The registry has twelve, so every conversation is above the cap (the fixture of `test_deferred_tools_agent`)."""
    assert settings.default_provider == "anthropic"
    return settings.model_copy(
        update={
            "anthropic_model": SONNET,
            "tool_selection_max": 7,
            "tool_selection_headroom": 3,
            "tool_selection_default": [DEFAULT_TOOL],
        }
    )


def _reply(n: int, reads: int = 1) -> Any:
    return ([text(f"Reply {n}")], "end_turn", {"cache_read_input_tokens": reads})


def _agent(settings, llm: ScriptedAnthropic, session_manager, cost_tracker, compactor: Compactor) -> Agent:
    agent = Agent(settings, llm.provider, session_manager, cost_tracker, _registry(), compactor=compactor)
    agent.tool_selector = ToolSelector(cast("Any", Manager([MEMORY_TOOL])), settings)
    return agent


def _server_compactor(settings, llm: ScriptedAnthropic, session_manager, cost_tracker) -> Compactor:
    server = ServerCompaction(settings, lambda _name, _model: llm.provider, lambda _name: False)
    return Compactor(
        None,
        None,
        cost_tracker,
        session_manager,
        None,
        provider="anthropic",
        is_free=False,
        at_tokens=LIMIT,
        to_tokens=50_000,
        server=server,
    )


async def _turn(agent: Agent, words: str, *, streaming: bool = False) -> None:
    if streaming:
        [c async for c in agent.handle_message_stream("user1", "test", words, memory=False)]
    else:
        await agent.handle_message("user1", "test", words, memory=False)


# ── The compaction request repeats the deferred turn ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("streaming", [False, True], ids=["handle_message", "handle_message_stream"])
async def test_the_compaction_request_repeats_the_deferred_turn_so_the_prompt_is_a_cache_read(
    deferred_settings, session_manager, cost_tracker, streaming
):
    await _onboarded(session_manager)
    llm = ScriptedAnthropic(deferred_settings, [_reply(1, BIG), _COMPACTED])
    async with llm:
        compactor = _server_compactor(deferred_settings, llm, session_manager, cost_tracker)
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker, compactor)
        await _turn(agent, "alpha", streaming=streaming)
        await agent.wait_compactions()

    turn, request = llm.requests
    # preconditions: the turn was deferred, with an addition, and the compaction request was made
    assert _declared(turn) == NAMES and len(_deferred(turn)) == 10
    assert _additions(turn) == [(1, ["t5", "t6"])]
    assert request["compaction"] == {"type": "summarize"}

    assert {key: value for key, value in request.items() if key != "compaction"} == turn
    assert _betas(llm, 1) == _betas(llm, 0) | {COMPACTION_BETA}
    assert _betas(llm, 1) == set(_BETA_FEATURES)  # every beta there is, one list of names
    assert BETA in _betas(llm, 1)


# ── After a compaction the tools the replaced messages surfaced are surfaced again, once ─────────────────────


async def test_after_a_server_compaction_the_block_comes_first_and_one_addition_names_the_whole_list(
    deferred_settings, session_manager, cost_tracker
):
    await _onboarded(session_manager)
    script = [_reply(1), _reply(2, BIG), _COMPACTED, _reply(3)]
    llm = ScriptedAnthropic(deferred_settings, script)
    async with llm:
        compactor = _server_compactor(deferred_settings, llm, session_manager, cost_tracker)
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker, compactor)
        await _turns(agent, "alpha", "beta")
        await agent.wait_compactions()
        session = await session_manager.get_or_create("user1", "test")
        listed = session.metadata["tool_list"]
        # preconditions: the list holds six tools, and the swap replaced the turns that surfaced them
        assert json.loads(listed) == [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL, "t8", "t2"]
        assert [m.role.value for m in session.messages] == ["system", "assistant"]
        await _turns(agent, "beta")  # ranks nothing new

    first, after = llm.requests[0], llm.requests[3]
    assert after["messages"][0] == {"role": "assistant", "content": [_BLOCK]}  # the block, first
    assert _roles(after) == ["assistant", "assistant", "user", "system"]
    assert _additions(after) == [(3, ["t5", "t6", "t8", "t2"])]  # the whole non-core list, one message, last
    assert _declared(after) == NAMES
    assert _raw_tools(llm, 3) == _raw_tools(llm, 0)  # the same bytes as before the compaction
    assert _system(after) == _system(first)
    assert json.dumps(after["system"]) == json.dumps(first["system"])
    session = await session_manager.get_or_create("user1", "test")
    assert session.metadata["tool_list"] == listed  # the kept list is the same after


async def test_after_a_summary_model_compaction_every_tool_of_the_list_is_surfaced_once_and_the_list_is_unchanged(
    deferred_settings, session_manager, cost_tracker
):
    """An endpoint without server compaction: the summary model replaces the first turn; the last exchange stays."""
    SWITCHES.switch_off("anthropic", Feature.SERVER_COMPACTION, 400)
    await _onboarded(session_manager)
    script = [_reply(1), _reply(2, BIG), ([text("THE SUMMARY")], "end_turn"), _reply(3)]
    llm = ScriptedAnthropic(deferred_settings, script)
    async with llm:
        server = ServerCompaction(deferred_settings, lambda _name, _model: llm.provider, lambda _name: False)
        compactor = Compactor(
            llm.provider,
            "claude-haiku-4-5-20251001",
            cost_tracker,
            session_manager,
            None,
            provider="anthropic",
            is_free=False,
            at_tokens=LIMIT,
            to_tokens=50_000,
            server=server,
        )
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker, compactor)
        await _turns(agent, "alpha", "beta")
        await agent.wait_compactions()
        session = await session_manager.get_or_create("user1", "test")
        listed = session.metadata["tool_list"]
        # preconditions: the summary took the first turn's place and the last exchange kept its record
        assert [m.role.value for m in session.messages] == ["system", "user", "assistant"]
        assert session.messages[1].tool_additions == ["t8", "t2"]
        await _turns(agent, "beta")

    summary_request, after = llm.requests[2], llm.requests[3]
    assert "tools" not in summary_request and "tool_addition" not in llm.raw_requests[2]
    assert _roles(after) == ["user", "system", "assistant", "user", "system"]  # the summary and the kept user merge
    assert _additions(after) == [(1, ["t8", "t2"]), (4, ["t5", "t6"])]  # in place, then the replaced turn's
    surfaced = [name for _, names in _additions(after) for name in names]
    assert sorted(surfaced) == sorted(["t5", "t6", "t8", "t2"])  # the whole non-core list, no tool twice
    assert _declared(after) == NAMES
    assert _raw_tools(llm, 3) == _raw_tools(llm, 0)
    session = await session_manager.get_or_create("user1", "test")
    assert session.metadata["tool_list"] == listed


async def test_a_compaction_block_that_reports_tool_changes_goes_back_unchanged_beside_the_one_addition(
    deferred_settings, session_manager, cost_tracker
):
    """The API may report the tools the summarized range surfaced in the block; it must come back as it was sent.
    Whether the addition that names the same tools again is accepted next to it is for the live check (slice 11)."""
    changes = [{"type": "tool_addition", "tool": {"type": "tool_reference", "name": n}} for n in ("t5", "t6")]
    block = {**_BLOCK, "tool_changes": changes}
    await _onboarded(session_manager)
    script = [_reply(1, BIG), ([block], "compaction", _COMPACTION_USAGE), _reply(2)]
    llm = ScriptedAnthropic(deferred_settings, script)
    async with llm:
        compactor = _server_compactor(deferred_settings, llm, session_manager, cost_tracker)
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker, compactor)
        await _turns(agent, "alpha")
        await agent.wait_compactions()
        await _turns(agent, "alpha")

    after = llm.requests[2]
    assert after["messages"][0] == {"role": "assistant", "content": [block]}  # byte for byte, tool_changes included
    assert _additions(after) == [(3, ["t5", "t6"])]  # still surfaced by Pincer, once


# ── The size estimate that decides when and how much to compact ──────────────────────────────────────────────


def test_the_size_estimate_counts_a_message_s_tool_additions_as_nothing():
    """A record is a handful of names; the tools they surface are counted once, in the request's overhead."""

    def history(names: list[str]) -> list[LLMMessage]:
        return [
            LLMMessage(role=MessageRole.USER, content="first " * 50, tool_additions=names),
            LLMMessage(role=MessageRole.ASSISTANT, content="reply " * 50),
            LLMMessage(role=MessageRole.USER, content="second " * 50, tool_additions=names),
            LLMMessage(role=MessageRole.ASSISTANT, content="reply " * 50),
            LLMMessage(role=MessageRole.USER, content="third " * 50),
        ]

    plain, recorded = history([]), history([f"tool_{i}" for i in range(1_000)])
    assert len(recorded[0].tool_additions) == 1_000  # precondition: there is a record to ignore

    assert [_chars(m) for m in recorded] == [_chars(m) for m in plain]
    measured = [LastRequest.measure(90_000, h, 4_000) for h in (plain, recorded)]
    assert measured[0] == measured[1]  # the same calibration, the same tokens per character
    cuts = [choose_cut(h, last, 82_500) for h, last in zip((plain, recorded), measured, strict=True)]
    assert cuts[0] == cuts[1] == 2  # precondition: the estimate asks for a cut part of the way, and it is the same one


# ── A compaction the endpoint rejects for the tool-changes beta ───────────────────────────────────────────────


async def test_a_compaction_rejected_for_the_tool_changes_beta_is_asked_again_list_shaped_in_the_same_call(
    deferred_settings, session_manager, cost_tracker, caplog
):
    reject = Reject(400, f"Unexpected value(s) `{BETA}` for the `anthropic-beta` header. Please consult our docs.")
    await _onboarded(session_manager)
    script = [_reply(1, BIG), reject, _COMPACTED, _reply(2, BIG), _COMPACTED]
    llm = ScriptedAnthropic(deferred_settings, script)
    async with llm:
        compactor = _server_compactor(deferred_settings, llm, session_manager, cost_tracker)
        agent = _agent(deferred_settings, llm, session_manager, cost_tracker, compactor)
        await _turns(agent, "alpha")
        await agent.wait_compactions()
        session = await session_manager.get_or_create("user1", "test")
        assert session.messages[0].content.endswith(_SUMMARY)  # the first compaction went through, on its retry
        assert not endpoint_capabilities(deferred_settings, "anthropic").tool_changes
        await _turns(agent, "beta")
        await agent.wait_compactions()

    deferred_turn, rejected, retry, turn, compaction_request = llm.requests
    assert BETA in _betas(llm, 0) and BETA in _betas(llm, 1)  # preconditions: the rejected one was deferred too
    assert _deferred(deferred_turn) and _deferred(rejected)
    assert BETA not in _betas(llm, 2) and COMPACTION_BETA in _betas(
        llm, 2
    )  # the retry: list-shaped, still a compaction
    assert _deferred(retry) == [] and _additions(retry) == []
    # the next turn and its compaction are list-shaped too, and the compaction still repeats the turn
    assert _deferred(turn) == [] and _additions(turn) == []
    assert _declared(turn) == [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL, "t8", "t2"]
    assert {k: v for k, v in compaction_request.items() if k != "compaction"} == turn
    assert BETA not in _betas(llm, 3) and BETA not in _betas(llm, 4)
    assert COMPACTION_BETA in _betas(llm, 4)
    switched = [r for r in caplog.records if "tool-changes beta" in r.getMessage()]
    assert len(switched) == 1  # logged once
    session = await session_manager.get_or_create("user1", "test")
    assert session.messages[0].content.endswith(_SUMMARY)  # and the second compaction went through


# ── Failover ─────────────────────────────────────────────────────────────────────────────────────────────────

KEPT = [DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL, "t8", "t2"]  # the list after the turns alpha and beta


def _failover_router(settings, claude: ScriptedAnthropic, gpt: ScriptedOpenAI) -> LLMRouter:
    router = LLMRouter.__new__(LLMRouter)
    router._settings = settings
    router._pool = {"anthropic": claude.provider, "openai": gpt.provider}
    router._on_demand = {}
    return router


def _with_openai(settings):
    return settings.model_copy(
        update={
            "fallback_providers": ["openai"],
            "openai_model": "gpt-4o",
            "openai_api_key": SecretStr("sk-test"),
            "responses_api_providers": [],  # Chat Completions
        }
    )


async def test_a_failover_to_the_openai_wire_declares_the_kept_list_in_order_and_back_on_claude_nothing_moved(
    deferred_settings, session_manager, cost_tracker
):
    settings = _with_openai(deferred_settings)
    await _onboarded(session_manager)
    claude = ScriptedAnthropic(settings, [_reply(1), _reply(2), Reject(400, "scripted failure"), _reply(4)])
    gpt = ScriptedOpenAI(settings, ["From the failover"], model="gpt-4o")
    async with claude:
        router = _failover_router(settings, claude, gpt)
        agent = Agent(settings, router, session_manager, cost_tracker, _registry())
        agent.tool_selector = ToolSelector(cast("Any", Manager([MEMORY_TOOL])), settings)
        await _turns(agent, "alpha", "beta")
        session = await session_manager.get_or_create("user1", "test")
        listed = session.metadata["tool_list"]
        assert json.loads(listed) == KEPT  # precondition: tools were added on the Anthropic wire
        await _turns(agent, "beta")  # Claude refuses this request, the OpenAI leaf serves it
        await _turns(agent, "beta")  # and Claude is back

    [gpt_request] = gpt.requests
    failed = claude.requests[2]
    assert _declared(failed) == NAMES and _additions(failed)  # precondition: the refused request was deferred
    assert [t["function"]["name"] for t in gpt_request["tools"]] == KEPT  # the same list, in the same order
    assert "tool_addition" not in json.dumps(gpt_request) and "defer_loading" not in json.dumps(gpt_request)
    assert [m["role"] for m in gpt_request["messages"]] == ["system", "user", "assistant", "user", "assistant", "user"]
    back = claude.requests[3]
    assert _raw_tools(claude, 3) == _raw_tools(claude, 0)  # the declared tools never moved
    assert _additions(back) == [(1, ["t5", "t6"]), (4, ["t8", "t2"])]  # nothing was added by the detour
    assert _roles(back) == ["user", "system", "assistant", "user", "system", "assistant", "user", "assistant", "user"]
    session = await session_manager.get_or_create("user1", "test")
    assert session.metadata["tool_list"] == listed


async def test_a_conversation_built_on_the_openai_wire_reaches_deferred_claude_with_its_additions_in_place(
    deferred_settings, session_manager, cost_tracker
):
    from openai_wire import chat_completions_settings

    openai_settings = chat_completions_settings(deferred_settings).model_copy(
        update={
            "tool_selection_max": 7,
            "tool_selection_headroom": 3,
            "tool_selection_default": [DEFAULT_TOOL],
        }
    )
    await _onboarded(session_manager)
    gpt = ScriptedOpenAI(openai_settings, ["Reply 1", "Reply 2"], model="gpt-4o")
    on_openai = Agent(openai_settings, gpt.provider, session_manager, cost_tracker, _registry())
    on_openai.tool_selector = ToolSelector(cast("Any", Manager([MEMORY_TOOL])), openai_settings)
    await _turns(on_openai, "alpha", "beta")
    session = await session_manager.get_or_create("user1", "test")
    assert json.loads(session.metadata["tool_list"]) == KEPT  # precondition: the list was built on the OpenAI wire
    assert [t["function"]["name"] for t in gpt.requests[1]["tools"]] == KEPT

    claude = ScriptedAnthropic(deferred_settings, [_reply(3)])
    async with claude:
        on_claude = Agent(deferred_settings, claude.provider, session_manager, cost_tracker, _registry())
        on_claude.tool_selector = ToolSelector(cast("Any", Manager([MEMORY_TOOL])), deferred_settings)
        await _turns(on_claude, "beta")

    [request] = claude.requests
    assert _declared(request) == NAMES and len(_deferred(request)) == 10  # the full registry, declared once
    assert BETA in _betas(claude, 0)
    assert _roles(request) == ["user", "system", "assistant", "user", "system", "assistant", "user"]
    assert _additions(request) == [(1, ["t5", "t6"]), (4, ["t8", "t2"])]  # the OpenAI turns' picks, in place
    session = await session_manager.get_or_create("user1", "test")
    assert json.loads(session.metadata["tool_list"]) == KEPT
