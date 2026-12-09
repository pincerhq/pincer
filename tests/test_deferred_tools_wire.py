"""Deferred tools on the Anthropic wire, at the provider (initiative sdk-upgrade-deferred-tools, slice 7).

On `anthropic` with an allow-listed model, a request that carries a `ToolPlan` declares every registered tool
in registry order (the non-core ones deferred), and the tools each message surfaced arrive as system-role
`tool_addition` messages placed after it. The tests call the provider with messages and a plan and read the
request body that went over the wire; the agent's side is in `test_deferred_tools_agent.py`.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from typing import Any

import pytest
from anthropic_sse import Reject, ScriptedAnthropic, compaction, marker_lifetimes, text
from openai_wire import ScriptedOpenAI, chat_completions_settings

from pincer.exceptions import LLMError
from pincer.llm.anthropic_common import AnthropicCompatibleProvider
from pincer.llm.base import (
    BaseLLMProvider,
    LLMMessage,
    LLMResponse,
    MessageRole,
    StreamTurnEvent,
    ToolCall,
    ToolPlan,
)
from pincer.llm.capabilities import SWITCHES, Feature, endpoint_capabilities

SONNET = "claude-sonnet-5-5"
DEFAULT_TOOL = "t0"
MEMORY_TOOL = "sqlite_vec_memory__store"
NAMES = [f"t{i}" for i in range(10)] + [MEMORY_TOOL, "google__get_message"]  # the last one is deferred
REGISTRY = [{"name": n, "description": f"{n} tool", "input_schema": {"type": "object"}} for n in NAMES]
CORE = frozenset({DEFAULT_TOOL, MEMORY_TOOL})
PLAN = ToolPlan(registry=REGISTRY, core=CORE)
KEPT = [s for s in REGISTRY if s["name"] in {DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL}]  # a conversation's list
FIVE_MINUTES = {"type": "ephemeral"}  # the breakpoint kind of the default `prompt_cache_ttl`
BETA = "inline-tools-2026-09-15"


def user(words: str, *surfaced: str) -> LLMMessage:
    return LLMMessage(role=MessageRole.USER, content=words, tool_additions=list(surfaced))


def addition(*names: str) -> dict[str, Any]:
    blocks = [{"type": "tool_addition", "tool": {"type": "tool_reference", "name": n}} for n in names]
    return {"role": "system", "content": blocks}


def betas(llm: ScriptedAnthropic, n: int = 0) -> set[str]:
    return set(llm.headers[n].get("anthropic-beta", "").split(","))


def roles(request: dict[str, Any]) -> list[str]:
    return [m["role"] for m in request["messages"]]


async def ask(
    settings,
    messages: list[LLMMessage],
    *,
    plan: ToolPlan | None = PLAN,
    model: str = SONNET,
    provider: str = "anthropic",
    tools: list[dict[str, Any]] | None = None,
) -> ScriptedAnthropic:
    llm = ScriptedAnthropic(settings, [([text("ok")], "end_turn")], provider=provider)
    async with llm:
        kwargs: dict[str, Any] = {"tool_plan": plan} if plan is not None else {}
        await llm.provider.complete(
            messages, tools=KEPT if tools is None else tools, model=model, system="sys", **kwargs
        )
    return llm


async def test_a_request_with_a_plan_declares_every_tool_and_puts_the_picks_after_the_user_message(settings):
    llm = await ask(settings, [user("alpha", "t5", "t6")])

    [request] = llm.requests
    assert [t["name"] for t in request["tools"]] == NAMES  # the whole registry, in registry order, not the list
    deferred = [t["name"] for t in request["tools"] if t.get("defer_loading")]
    assert deferred == [n for n in NAMES if n not in CORE]  # exactly the non-core ones
    assert request["messages"] == [{"role": "user", "content": "alpha"}, addition("t5", "t6")]
    assert BETA in betas(llm)


async def test_the_declared_tools_are_the_same_bytes_on_every_request_whatever_was_added(settings):
    first = await ask(settings, [user("alpha", "t5", "t6")])
    second = await ask(
        settings,
        [
            user("alpha", "t5", "t6"),
            LLMMessage(role=MessageRole.ASSISTANT, content="Reply 1"),
            user("beta", "t8", "t2"),
        ],
    )

    def declared(llm: ScriptedAnthropic) -> str:
        return json.dumps(json.loads(llm.raw_requests[0])["tools"], separators=(",", ":"))

    assert roles(second.requests[0]) == ["user", "system", "assistant", "user", "system"]  # precondition: it differs
    assert declared(first) == declared(second)
    assert [m["content"] for m in second.requests[0]["messages"] if m["role"] == "system"] == [
        addition("t5", "t6")["content"],
        addition("t8", "t2")["content"],
    ]  # the earlier addition is sent again in place


async def test_the_tools_breakpoint_sits_on_the_last_tool_that_is_not_deferred(settings):
    llm = await ask(settings, [user("alpha", "t5")])

    [request] = llm.requests
    assert request["tools"][-1]["name"] == "google__get_message"
    assert request["tools"][-1].get("defer_loading")  # precondition: the registry ends on a deferred tool
    marked = [t["name"] for t in request["tools"] if "cache_control" in t]
    assert marked == [MEMORY_TOOL]  # the API answers 400 to a breakpoint on a deferred tool
    assert next(t for t in request["tools"] if t["name"] == MEMORY_TOOL)["cache_control"] == FIVE_MINUTES
    assert request["system"][0]["cache_control"] == FIVE_MINUTES
    assert request["cache_control"] == {"type": "ephemeral"}


@pytest.mark.parametrize("ttl", ["5m", "1h"])
async def test_a_one_hour_breakpoint_never_comes_after_a_five_minute_one_in_deferred_mode(settings, ttl):
    """The API renders the tools, the system prompt, then the messages (additions included), and wants the longer
    lifetimes first."""
    llm = await ask(settings.model_copy(update={"prompt_cache_ttl": ttl}), [user("alpha", "t5")])

    [request] = llm.requests
    assert [m["role"] for m in request["messages"]] == ["user", "system"]  # precondition: an addition is sent
    lifetimes = marker_lifetimes(request)
    assert len(lifetimes) == 3  # precondition: the last non-deferred tool, the system prompt, the conversation
    assert lifetimes == sorted(lifetimes, reverse=True)


async def test_a_plan_with_no_core_tool_puts_no_breakpoint_on_the_tools_and_keeps_the_others(settings):
    llm = await ask(settings, [user("alpha", "t5")], plan=ToolPlan(registry=REGISTRY, core=frozenset()))

    [request] = llm.requests
    assert all(t.get("defer_loading") for t in request["tools"])  # precondition: nothing is declared normally
    assert not any("cache_control" in t for t in request["tools"])
    assert request["system"][0]["cache_control"] == FIVE_MINUTES
    assert request["cache_control"] == {"type": "ephemeral"}


@pytest.mark.parametrize("model", ["claude-sonnet-5", "claude-haiku-4-5", "claude-opus-5-5", "gpt-5.2"])
async def test_a_model_outside_the_allow_list_gets_the_list_without_the_beta(settings, model):
    llm = await ask(settings, [user("alpha", "t5", "t6")], model=model)

    [request] = llm.requests
    assert [t["name"] for t in request["tools"]] == [t["name"] for t in KEPT]
    assert not any("defer_loading" in t for t in request["tools"])
    assert roles(request) == ["user"]
    assert BETA not in betas(llm)


@pytest.mark.parametrize("model", ["claude-sonnet-5-5-20260301", "anthropic/claude-sonnet-5.5", "CLAUDE-SONNET-5-5"])
async def test_a_spelling_of_sonnet_5_5_is_in_the_allow_list(settings, model):
    llm = await ask(settings, [user("alpha", "t5")], model=model)

    [request] = llm.requests
    assert [t["name"] for t in request["tools"]] == NAMES
    assert BETA in betas(llm)


async def test_a_compatible_endpoint_gets_the_list_even_on_an_allow_listed_model(settings):
    compatible = settings.model_copy(
        update={
            "anthropic_compatible_provider": "my-claude",
            "anthropic_compatible_base_url": "https://proxy.example/v1",
            "anthropic_compatible_model": SONNET,
        }
    )
    llm = await ask(compatible, [user("alpha", "t5", "t6")], provider="my-claude")

    [request] = llm.requests
    assert [t["name"] for t in request["tools"]] == [t["name"] for t in KEPT]
    assert not any("defer_loading" in t for t in request["tools"])
    assert roles(request) == ["user"]
    assert BETA not in betas(llm)


async def test_an_addition_names_neither_a_core_tool_nor_one_that_is_not_declared(settings):
    llm = await ask(settings, [user("alpha", "t5", DEFAULT_TOOL, "slack__gone", MEMORY_TOOL, "t5", "t6")])

    [request] = llm.requests
    assert request["messages"][1] == addition("t5", "t6")  # a tool once, in the record's order


async def test_a_record_that_names_nothing_to_surface_adds_no_message(settings):
    llm = await ask(settings, [user("alpha", DEFAULT_TOOL, "slack__gone"), user("beta")])

    [request] = llm.requests
    assert request["messages"] == [{"role": "user", "content": "alpha\nbeta"}]  # no system message in between


async def test_without_a_plan_the_records_are_not_sent(settings):
    llm = await ask(settings, [user("alpha", "t5", "t6")], plan=None)

    [request] = llm.requests
    assert [t["name"] for t in request["tools"]] == [t["name"] for t in KEPT]
    assert roles(request) == ["user"]
    assert BETA not in betas(llm)


async def test_a_streamed_request_is_deferred_like_a_complete_one(settings):
    llm = ScriptedAnthropic(settings, [([text("ok")], "end_turn")])
    async with llm:
        events = [
            e
            async for e in llm.provider.stream_turn(
                [user("alpha", "t5")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN
            )
        ]

    assert events[-1].response is not None
    [request] = llm.requests
    assert [t["name"] for t in request["tools"]] == NAMES
    assert request["messages"] == [{"role": "user", "content": "alpha"}, addition("t5")]
    assert BETA in betas(llm)


async def test_the_openai_wire_ignores_the_plan_and_the_records(settings):
    settings = chat_completions_settings(settings)
    llm = ScriptedOpenAI(settings, ["Hello"], model="gpt-4o")

    await llm.provider.complete([user("alpha", "t5", "t6")], tools=KEPT, tool_plan=PLAN)

    [request] = llm.requests
    assert [t["function"]["name"] for t in request["tools"]] == [t["name"] for t in KEPT]
    assert not any(m["role"] == "system" and "tool_addition" in json.dumps(m) for m in request["messages"])
    assert "tool_addition" not in json.dumps(request)


def test_a_provider_defers_nothing_unless_it_says_so():
    class Plain(BaseLLMProvider):
        async def complete(self, *args: Any, **kwargs: Any) -> Any:
            raise NotImplementedError

        async def close(self) -> None:
            return None

    assert Plain().defers_tools() is False


async def test_the_default_stream_hands_the_plan_to_complete_whether_or_not_there_is_one():
    class OnlyComplete(BaseLLMProvider):
        def __init__(self) -> None:
            self.seen: list[dict[str, Any]] = []

        async def complete(self, messages=None, tools=None, **kwargs):  # type: ignore[override]
            self.seen.append(kwargs)
            return LLMResponse(content="ok")

        async def close(self) -> None:
            return None

    provider = OnlyComplete()
    [e async for e in provider.stream_turn([user("alpha")], tools=KEPT, tool_plan=PLAN)]
    [e async for e in provider.stream_turn([user("alpha")], tools=KEPT)]

    with_plan, without = provider.seen
    assert with_plan["tool_plan"] is PLAN
    assert without["tool_plan"] is None


@pytest.mark.parametrize(
    ("model", "expected"),
    [(SONNET, True), ("claude-sonnet-5", False), ("claude-haiku-4-5", False)],
)
def test_the_anthropic_leaf_defers_tools_on_an_allow_listed_model(settings, model, expected):
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    leaf = AnthropicCompatibleProvider(settings.model_copy(update={"anthropic_model": model}), "anthropic")

    assert leaf.defers_tools() is expected


def test_no_provider_is_asked_about_a_model_the_agent_does_not_pass_one():
    """`defers_tools()` answers for the provider's own default model: no caller passes another, so none takes one."""
    import inspect

    from pincer.llm.anthropic_common import AnthropicCompatibleProvider
    from pincer.llm.router import LLMRouter

    for owner in (BaseLLMProvider, AnthropicCompatibleProvider, LLMRouter):
        assert list(inspect.signature(owner.defers_tools).parameters) == ["self"], owner.__name__


def test_a_compatible_endpoint_defers_no_tools(settings):
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    compatible = settings.model_copy(
        update={
            "anthropic_compatible_provider": "my-claude",
            "anthropic_compatible_base_url": "https://proxy.example/v1",
            "anthropic_compatible_model": SONNET,
        }
    )

    assert AnthropicCompatibleProvider(compatible, "my-claude").defers_tools() is False


async def test_the_router_answers_for_its_primary_and_hands_the_plan_to_whoever_serves(settings):
    from types import SimpleNamespace

    from pincer.llm.router import LLMRouter

    class Leaf(BaseLLMProvider):
        def __init__(self, defers: bool) -> None:
            self.defers = defers
            self.seen: list[Any] = []

        def defers_tools(self) -> bool:
            return self.defers

        async def complete(self, messages=None, **kwargs):  # type: ignore[override]
            self.seen.append(kwargs)
            return LLMResponse(content="ok")

        async def stream_turn(self, messages=None, **kwargs):  # type: ignore[override]
            self.seen.append(kwargs)
            yield StreamTurnEvent(response=LLMResponse(content="ok"))

        async def close(self) -> None:
            return None

    primary, other = Leaf(True), Leaf(False)
    router = LLMRouter.__new__(LLMRouter)
    router._settings = SimpleNamespace(default_provider="primary", fallback_providers=["other"])
    router._pool = {"primary": primary, "other": other}
    router._on_demand = {}

    assert router.defers_tools() is True
    router._pool = {"primary": other, "other": primary}
    assert router.defers_tools() is False  # the primary decides, not any leaf
    router._pool = {"primary": primary, "other": other}

    await router.complete([user("alpha")], tools=KEPT, tool_plan=PLAN)
    await router.complete([user("alpha")], tools=KEPT)
    [e async for e in router.stream_turn([user("alpha")], tools=KEPT, tool_plan=PLAN)]
    [e async for e in router.stream_turn([user("alpha")], tools=KEPT)]

    complete_with, complete_without, stream_with, stream_without = primary.seen
    assert complete_with["tool_plan"] is PLAN
    assert stream_with["tool_plan"] is PLAN
    # a request without a plan says so, to every provider
    assert complete_without["tool_plan"] is None
    assert stream_without["tool_plan"] is None


# ── Placement: a system message follows a whole run of user messages (slice 7b) ─────────────────────────────
#
# The API takes a mid-conversation system message only as the last entry or before an assistant turn. The
# converter merges consecutive same-role messages, so a record is rendered after the MERGED run, never after
# the message that carries it.


async def test_an_unanswered_user_message_is_merged_with_the_next_and_the_addition_follows_both(settings):
    llm = await ask(settings, [user("first, never answered", "t5"), user("second")])

    [request] = llm.requests
    assert request["messages"] == [
        {"role": "user", "content": "first, never answered\nsecond"},
        addition("t5"),
    ]


async def test_every_record_of_a_run_is_surfaced_by_one_message_after_the_run(settings):
    llm = await ask(settings, [user("a", "t5"), user("b", "t6", "t5"), user("c")])

    [request] = llm.requests
    assert request["messages"] == [{"role": "user", "content": "a\nb\nc"}, addition("t5", "t6")]


async def test_a_request_that_ends_in_a_user_run_gets_the_addition_last(settings):
    reply = LLMMessage(role=MessageRole.ASSISTANT, content="Reply 1")
    llm = await ask(settings, [user("alpha", "t5"), reply, user("beta", "t8"), user("gamma")])

    [request] = llm.requests
    assert roles(request) == ["user", "system", "assistant", "user", "system"]
    assert request["messages"][-1] == addition("t8")


def _call(*ids: str) -> LLMMessage:
    return LLMMessage(
        role=MessageRole.ASSISTANT, content="", tool_calls=[ToolCall(id=i, name="t1", arguments={}) for i in ids]
    )


def _result(call_id: str, *surfaced: str) -> LLMMessage:
    return LLMMessage(
        role=MessageRole.TOOL_RESULT, content=f"result {call_id}", tool_call_id=call_id, tool_additions=list(surfaced)
    )


@pytest.mark.parametrize("carrier", [0, 1, 2], ids=["first result", "middle result", "last result"])
async def test_parallel_tool_results_are_followed_by_one_addition_whichever_carries_the_record(settings, carrier):
    records = [["t5"] if i == carrier else [] for i in range(3)]
    results = [_result(f"c{i}", *records[i]) for i in range(3)]
    llm = await ask(settings, [user("alpha"), _call("c0", "c1", "c2"), *results])

    [request] = llm.requests
    assert roles(request) == ["user", "assistant", "user", "system"]
    assert [b["tool_use_id"] for b in request["messages"][2]["content"]] == ["c0", "c1", "c2"]  # one merged message
    assert request["messages"][-1] == addition("t5")


async def test_a_record_of_a_message_the_validator_strips_goes_with_it(settings):
    """An orphan tool result (no call before it) is stripped; the survivor's record stays, the orphan's is gone."""
    reply = LLMMessage(role=MessageRole.ASSISTANT, content="hi")
    llm = await ask(settings, [user("alpha", "t5"), _result("zz", "t6"), reply, user("beta")])

    [request] = llm.requests
    assert roles(request) == ["user", "system", "assistant", "user"]
    assert request["messages"][1] == addition("t5")  # t6 sat on the stripped result and is not named


async def test_an_unanswered_call_the_validator_drops_leaves_the_addition_after_the_merged_run(settings):
    llm = await ask(settings, [user("alpha", "t5"), _call("c0"), user("beta")])

    [request] = llm.requests
    assert request["messages"] == [{"role": "user", "content": "alpha\nbeta"}, addition("t5")]


async def test_a_record_on_a_compaction_block_is_not_rendered(settings):
    block = LLMMessage(
        role=MessageRole.SYSTEM,
        content="summary",
        raw=[{"type": "compaction", "content": "summary"}],
        wire=f"anthropic:{SONNET}",
        tool_additions=["t6"],
    )
    llm = await ask(settings, [block, user("alpha", "t5")])

    [request] = llm.requests
    assert request["messages"][0]["role"] == "assistant"  # precondition: the block went out as the first message
    assert roles(request) == ["assistant", "user", "system"]
    assert request["messages"][-1] == addition("t5")


def _reply(words: str = "ok") -> LLMMessage:
    return LLMMessage(role=MessageRole.ASSISTANT, content=words)


def _compaction_block() -> LLMMessage:
    return LLMMessage(
        role=MessageRole.SYSTEM,
        content="summary",
        raw=[{"type": "compaction", "content": "s"}],
        wire=f"anthropic:{SONNET}",
    )


# (label, history, the roles of the request): every shape a history can take around a record
SHAPES = [
    ("unanswered user then user", [user("a", "t5"), user("b")], ["user", "system"]),
    ("healthy turns", [user("a", "t5"), _reply(), user("b")], ["user", "system", "assistant", "user"]),
    ("ends in a user run", [user("a"), _reply(), user("b", "t5")], ["user", "assistant", "user", "system"]),
    (
        "compaction block first",
        [_compaction_block(), user("a", "t5"), _reply(), user("b")],
        ["assistant", "user", "system", "assistant", "user"],
    ),
    ("unanswered call dropped", [user("a", "t5"), _call("c0"), user("b")], ["user", "system"]),
    (
        "parallel results",
        [user("a"), _call("c0", "c1"), _result("c0", "t5"), _result("c1")],
        ["user", "assistant", "user", "system"],
    ),
    (
        "orphan result",
        [user("a", "t5"), _result("zz", "t6"), _reply(), user("b")],
        ["user", "system", "assistant", "user"],
    ),
    (
        "tool step, reply, next user",
        [user("a"), _call("c0"), _result("c0", "t5"), _reply(), user("b")],
        ["user", "assistant", "user", "system", "assistant", "user"],
    ),
    (
        "tool step, cancelled, next user",
        [user("a"), _call("c0"), _result("c0", "t5"), user("b")],
        ["user", "assistant", "user", "system"],
    ),
    ("view cut to start at an assistant", [_reply("x"), user("b", "t5")], ["user", "assistant", "user", "system"]),
]


@pytest.mark.parametrize(("history", "expected"), [pytest.param(h, r, id=label) for label, h, r in SHAPES])
def test_a_system_message_is_only_ever_followed_by_an_assistant_or_nothing(settings, history, expected):
    provider = AnthropicCompatibleProvider(settings, "anthropic")
    deferrable = frozenset(n for n in NAMES if n not in CORE)

    out = provider._convert_messages(history, SONNET, deferrable)

    assert [m["role"] for m in out] == expected
    followers = [out[i + 1]["role"] for i, m in enumerate(out[:-1]) if m["role"] == "system"]
    assert all(role == "assistant" for role in followers)  # the API rule, whatever the shape
    surfaced = [b["tool"]["name"] for m in out if m["role"] == "system" for b in m["content"]]
    assert surfaced == ["t5"]  # the carrier's tool, once; never the stripped orphan's t6
    assert "_surfaced" not in json.dumps(out)


def test_a_tool_is_surfaced_once_in_the_whole_request_not_once_per_message(settings):
    provider = AnthropicCompatibleProvider(settings, "anthropic")
    deferrable = frozenset({"t5", "t6", "t7", "t8"})
    history = [user("a", "t5", "t6"), _reply(), user("b", "t5", "t8"), _reply(), user("c", "t5", "t6")]

    out = provider._convert_messages(history, SONNET, deferrable)

    # the second message names t5 again and adds t8; the third names only tools already surfaced
    assert [m for m in out if m["role"] == "system"] == [addition("t5", "t6"), addition("t8")]
    assert roles({"messages": out}) == ["user", "system", "assistant", "user", "system", "assistant", "user"]


@pytest.mark.parametrize("deferrable", [frozenset({"t5"}), None], ids=["deferred", "list mode"])
def test_no_caller_of_the_converter_ever_sees_the_private_tag(settings, deferrable):
    provider = AnthropicCompatibleProvider(settings, "anthropic")
    history = [user("a", "t5"), user("b", "t5"), _call("c0"), _result("c0", "t5"), user("c")]

    assert "_surfaced" not in json.dumps(provider._convert_messages(history, SONNET, deferrable))
    # the request bodies of complete, stream_turn and compact all come from `_build_kwargs`
    plan = PLAN if deferrable is not None else None
    for tool_plan in (plan, None):
        body = provider._build_kwargs(history, KEPT, SONNET, None, "sys", tool_plan=tool_plan)
        assert "_surfaced" not in json.dumps(body)
    assert "_surfaced" not in json.dumps(provider._validate_api_messages([{"role": "user", "content": "x"}]))


# ── the repair of tool pairs before a request, and the request's own validator ─────────────────────────────────
# The agent repairs a history (`_sanitize_tool_pairs`) before it records the tools a turn surfaced, on the claim that
# the converter's validator (`_validate_api_messages`, pass 2) then drops nothing, so no record is lost with a
# message. It holds because the repair is the stricter of the two.


def _tagged(history: list[LLMMessage]) -> list[LLMMessage]:
    """`history` with a tool of its own recorded on every user and tool-result message (t0, t1, ...)."""
    names = iter(f"t{i}" for i in range(len(history)))
    return [
        dataclasses.replace(m, tool_additions=[next(names)])
        if m.role in {MessageRole.USER, MessageRole.TOOL_RESULT}
        else m
        for m in history
    ]


def _lost(settings, history: list[LLMMessage]) -> tuple[set[str], int, int]:
    """What the converter's validator drops from `history`: the recorded tools missing from the request's additions,
    the tool calls and the tool results that did not make it."""
    provider = AnthropicCompatibleProvider(settings, "anthropic")
    wanted = {n for m in history for n in m.tool_additions}
    request = provider._convert_messages(history, SONNET, frozenset(wanted))
    surfaced = {block["tool"]["name"] for m in request if m["role"] == "system" for block in m["content"]}
    blocks = [b for m in request if isinstance(m["content"], list) for b in m["content"]]
    calls = sum(len(m.tool_calls) for m in history)
    results = sum(1 for m in history if m.role == MessageRole.TOOL_RESULT)
    sent_calls = sum(1 for b in blocks if b.get("type") == "tool_use")
    sent_results = sum(1 for b in blocks if b.get("type") == "tool_result")
    return wanted - surfaced, calls - sent_calls, results - sent_results


def _reply_with_raw(*ids: str) -> LLMMessage:
    """An assistant message of this wire that still holds its own output, as a response left it."""
    blocks = [{"type": "tool_use", "id": i, "name": "t1", "input": {}} for i in ids]
    return dataclasses.replace(_call(*ids), raw=blocks, wire=f"anthropic:{SONNET}")


def _summary_block() -> LLMMessage:
    return LLMMessage(
        role=MessageRole.SYSTEM,
        content="[Previous conversation summary]\nS",
        raw=[{"type": "compaction", "content": "S", "signature": "SIG"}],
        wire=f"anthropic:{SONNET}",
    )


def _res(call_id: str) -> LLMMessage:
    return _result(call_id)


# (history, whether the validator alone would drop a recorded tool with its message: the control's expectation)
PAIR_HISTORIES = {
    "cross-run orphan result": (
        [
            user("a"),
            _call("c1"),
            _res("c1"),
            user("b"),
            _res("c1"),
            LLMMessage(role=MessageRole.ASSISTANT, content="ok"),
        ],
        False,  # the validator is the more lenient: a result whose id some call had is kept (the repair strips it)
    ),
    "id answered twice": ([user("a"), _call("c1"), _res("c1"), _res("c1")], False),
    "assistant rebuilt from its tool calls": (
        [
            user("a"),
            _reply_with_raw("c1", "c2"),
            _res("c1"),
            user("b"),
            LLMMessage(role=MessageRole.ASSISTANT, content="ok"),
        ],
        False,
    ),
    "compaction block first": (
        [_summary_block(), user("a"), _call("c1"), _res("c1"), _res("c9"), user("b")],
        True,
    ),
    "trailing orphan result": ([user("a"), _call("c1"), _res("c1"), user("b"), _res("zz")], True),
    "trailing unanswered call": ([user("a"), _call("c1"), _res("c1"), user("b"), _call("c2")], False),
    "an intact history": (
        [user("a"), _call("c1"), _res("c1"), LLMMessage(role=MessageRole.ASSISTANT, content="ok"), user("b")],
        False,
    ),
}


@pytest.mark.parametrize("name", PAIR_HISTORIES)
def test_a_repaired_history_loses_nothing_to_the_validator(settings, name):
    from pincer.core.agent import _sanitize_tool_pairs

    history = _tagged(PAIR_HISTORIES[name][0])
    repaired = _sanitize_tool_pairs(history)

    assert _lost(settings, repaired) == (set(), 0, 0)
    assert any(m.tool_additions for m in repaired)  # precondition: there are records to lose


@pytest.mark.parametrize("name", PAIR_HISTORIES)
def test_the_validator_alone_drops_what_the_repair_would_have(settings, name):
    """The control: the check above can fail. Skip the repair and a history with an orphan result loses its record to
    the validator; one whose only orphan is a call, or none, loses none."""
    history, loses_a_record = PAIR_HISTORIES[name]
    lost_names, _, _ = _lost(settings, _tagged(history))

    assert bool(lost_names) is loses_a_record


# ── an endpoint that rejects the beta (slice 9): list mode, in the same call, remembered ──────────────────────


def unknown_beta(*names: str) -> str:
    """Anthropic's own wording of a beta header it does not know (the one Foundry uses too)."""
    listed = ", ".join(f"`{n}`" for n in names)
    return f"Unexpected value(s) {listed} for the `anthropic-beta` header. Please consult our documentation."


async def test_a_rejected_tool_changes_beta_is_retried_in_list_mode_in_the_same_call(settings):
    script = [Reject(400, unknown_beta(BETA)), ([text("ok")], "end_turn")]
    async with ScriptedAnthropic(settings, script) as llm:
        response = await llm.provider.complete(
            [user("alpha", "t5", "t6")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN
        )

    first, retry = llm.requests
    assert response.content == "ok"  # the user gets an answer
    assert BETA in betas(llm, 0) and roles(first) == ["user", "system"]  # precondition: the first was deferred
    assert [t["name"] for t in retry["tools"]] == [t["name"] for t in KEPT]  # the kept list, not the registry
    assert roles(retry) == ["user"]
    assert BETA not in betas(llm, 1)
    assert "defer_loading" not in llm.raw_requests[1]


async def test_a_missing_beta_header_is_retried_in_list_mode_in_the_same_call(settings, caplog):
    """A gateway that strips the beta header makes the API answer 400 to the `tool_addition` block (measured live
    on Anthropic direct): the user's message is answered in list mode, not failed."""
    caplog.set_level(logging.WARNING, logger="pincer.llm.capabilities")
    rejected = f"messages.1.content.0: `tool_addition` blocks require anthropic-beta: {BETA}"
    script = [Reject(400, rejected), ([text("ok")], "end_turn")]
    async with ScriptedAnthropic(settings, script) as llm:
        response = await llm.provider.complete(
            [user("alpha", "t5", "t6")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN
        )

    first, retry = llm.requests
    assert response.content == "ok"  # the user gets an answer
    assert len(llm.requests) == 2
    assert roles(first) == ["user", "system"]  # precondition: the first try was deferred, with an addition
    assert [t["name"] for t in retry["tools"]] == [t["name"] for t in KEPT]  # the kept list, not the registry
    assert roles(retry) == ["user"]
    assert BETA not in betas(llm, 1)
    assert "defer_loading" not in llm.raw_requests[1]
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        _off_log("anthropic", f"`tool_addition` blocks require anthropic-beta: {BETA}")
    ]
    assert not endpoint_capabilities(settings, "anthropic").tool_changes


@pytest.mark.parametrize(
    ("rejected", "said"),
    [
        (
            "messages.1.role: Input should be 'user' or 'assistant'",
            "messages.1.role: Input should be 'user' or 'assistant'",
        ),
        (
            "messages.1.content.0: Input tag 'tool_addition' found using 'type' does not match the expected tags",
            "Input tag 'tool_addition' found using 'type'",
        ),
    ],
    ids=["role", "union-tag"],
)
async def test_an_endpoint_without_the_beta_is_retried_in_list_mode_in_the_same_call(settings, caplog, rejected, said):
    """The schema's own 400s to our blocks on an endpoint that does not know the beta (wording unmeasured live):
    the user's message is answered in list mode, not failed."""
    caplog.set_level(logging.WARNING, logger="pincer.llm.capabilities")
    script = [Reject(400, rejected), ([text("ok")], "end_turn")]
    async with ScriptedAnthropic(settings, script) as llm:
        response = await llm.provider.complete(
            [user("alpha", "t5", "t6")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN
        )

    first, retry = llm.requests
    assert response.content == "ok"  # the user gets an answer
    assert len(llm.requests) == 2
    assert roles(first) == ["user", "system"]  # precondition: the first try was deferred, with an addition
    assert [t["name"] for t in retry["tools"]] == [t["name"] for t in KEPT]  # the kept list, not the registry
    assert roles(retry) == ["user"]
    assert BETA not in betas(llm, 1)
    assert "defer_loading" not in llm.raw_requests[1]
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [_off_log("anthropic", said)]
    assert not endpoint_capabilities(settings, "anthropic").tool_changes


def _off_log(endpoint: str, said: str) -> str:
    return (
        f"Endpoint {endpoint} rejected the mid-conversation tool-changes beta (HTTP 400): deferred tools are off for "
        "it from now on, so each request declares the conversation's tool list (until restart); "
        f'the endpoint said: "{said}"'
    )


async def test_the_warning_quotes_what_the_endpoint_matched_and_not_the_rest_of_its_answer(settings, caplog):
    """A gateway can fill its answer with the request it rejected: only the shape that proved the missing feature
    is quoted."""
    caplog.set_level(logging.WARNING, logger="pincer.llm.capabilities")
    echoed = "messages.1.content.0.tool_addition: Extra inputs are not permitted. input: {'text': 'my private note'}"
    async with ScriptedAnthropic(settings, [Reject(400, echoed), ([text("ok")], "end_turn")]) as llm:
        await llm.provider.complete([user("alpha", "t5")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN)

    assert len(llm.requests) == 2  # precondition: the answer was recognised and the call went on
    assert [r.getMessage() for r in caplog.records] == [
        _off_log("anthropic", "tool_addition: Extra inputs are not permitted")
    ]


async def test_the_warning_quotes_the_first_shape_that_names_the_feature(settings, caplog):
    """Two shapes in one answer can prove the same feature: the unknown-beta text, listed first, is what is quoted."""
    caplog.set_level(logging.WARNING, logger="pincer.llm.capabilities")
    both = f"{unknown_beta(BETA)} messages.1.content.0.tool_addition: Extra inputs are not permitted"
    async with ScriptedAnthropic(settings, [Reject(400, both), ([text("ok")], "end_turn")]) as llm:
        await llm.provider.complete([user("alpha", "t5")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN)

    assert len(llm.requests) == 2  # precondition: the answer was recognised
    [record] = caplog.records
    assert record.getMessage() == _off_log("anthropic", f"Unexpected value(s) `{BETA}` for the `anthropic-beta` header")


async def test_the_warning_cuts_what_the_endpoint_said_at_200_characters(settings, caplog):
    caplog.set_level(logging.WARNING, logger="pincer.llm.capabilities")
    long_name = "x" * 300
    rejected = f"Unexpected value(s) `{BETA}`, `{long_name}` for the `anthropic-beta` header"
    async with ScriptedAnthropic(settings, [Reject(400, rejected), ([text("ok")], "end_turn")]) as llm:
        await llm.provider.complete([user("alpha", "t5")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN)

    assert len(llm.requests) == 2  # precondition: the answer was recognised
    [record] = caplog.records
    assert record.getMessage() == _off_log("anthropic", rejected[:200] + "...")
    assert len(rejected) > 200  # precondition: there was something to cut


async def test_the_switch_is_remembered_and_logged_once_naming_the_endpoint(settings, caplog):
    caplog.set_level(logging.WARNING, logger="pincer.llm.capabilities")
    script = [
        Reject(400, unknown_beta(BETA)),
        ([text("1")], "end_turn"),
        ([text("2")], "end_turn"),
        ([text("3")], "end_turn"),
    ]
    async with ScriptedAnthropic(settings, script) as llm:
        for _ in range(3):
            await llm.provider.complete([user("alpha", "t5")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN)

    assert len(llm.requests) == 4  # one rejected try, then one request per call and none rejected again
    assert BETA in betas(llm, 0)  # precondition: the first try was deferred
    assert all(BETA not in betas(llm, n) for n in (1, 2, 3))
    assert all(roles(r) == ["user"] for r in llm.requests[1:])
    assert not endpoint_capabilities(settings, "anthropic").tool_changes
    # the agent asks per turn: it builds no plan once the endpoint is off
    assert llm.provider.defers_tools() is False
    assert [s.feature for s in SWITCHES.listed()] == [Feature.TOOL_CHANGES]
    assert [r.getMessage() for r in caplog.records] == [
        _off_log("anthropic", f"Unexpected value(s) `{BETA}` for the `anthropic-beta` header")
    ]


async def test_a_rejected_tool_changes_beta_is_retried_in_list_mode_when_streaming_too(settings):
    script = [Reject(400, unknown_beta(BETA)), ([text("ok")], "end_turn"), ([text("2")], "end_turn")]
    async with ScriptedAnthropic(settings, script) as llm:
        events = []
        for _ in range(2):
            events.append(
                [
                    e
                    async for e in llm.provider.stream_turn(
                        [user("alpha", "t5", "t6")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN
                    )
                ]
            )

    assert BETA in betas(llm, 0) and roles(llm.requests[0]) == ["user", "system"]  # precondition: deferred first
    assert len(llm.requests) == 3  # the rejected try, its retry, the second turn's single request
    for n in (1, 2):
        assert [t["name"] for t in llm.requests[n]["tools"]] == [t["name"] for t in KEPT]
        assert roles(llm.requests[n]) == ["user"] and BETA not in betas(llm, n)
    texts = [[e.text for e in turn if e.text] for turn in events]
    assert texts == [["ok"], ["2"]]  # the text arrived once, from the retry


def _listed(settings, *names: str):
    """`settings` with a compatible endpoint `my-claude` that is listed for tool changes beside `names`."""
    return settings.model_copy(
        update={
            "anthropic_compatible_provider": "my-claude",
            "anthropic_compatible_base_url": "https://proxy.example/v1",
            "anthropic_compatible_model": SONNET,
            "tool_changes_providers": list(names),
        }
    )


async def test_a_rejection_switches_off_that_endpoint_only(settings):
    both = _listed(settings, "anthropic", "my-claude")
    gateway = ScriptedAnthropic(
        both, [Reject(400, unknown_beta(BETA)), ([text("ok")], "end_turn")], provider="my-claude"
    )
    direct = ScriptedAnthropic(both, [([text("ok")], "end_turn")], provider="anthropic")
    async with gateway, direct:
        messages = [user("alpha", "t5", "t6")]
        await gateway.provider.complete(messages, tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN)
        await direct.provider.complete(messages, tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN)

    assert BETA in betas(gateway, 0)  # precondition: the listed gateway was first sent deferred
    assert roles(gateway.requests[1]) == ["user"] and BETA not in betas(gateway, 1)  # and then list mode
    [request] = direct.requests
    assert BETA in betas(direct) and [t["name"] for t in request["tools"]] == NAMES  # the other endpoint still defers
    assert roles(request) == ["user", "system"]
    assert [(s.endpoint, s.feature) for s in SWITCHES.listed()] == [("my-claude", Feature.TOOL_CHANGES)]
    assert endpoint_capabilities(both, "anthropic").tool_changes
    assert not endpoint_capabilities(both, "my-claude").tool_changes


OWN_400S = [
    "tool_addition/tool_removal references unknown tool 'slack__gone'",
    "Tool 'google__get_message' cannot have both defer_loading=true and cache_control set. "
    "Tools with defer_loading cannot use prompt caching.",
]


@pytest.mark.parametrize("message", OWN_400S, ids=["unknown tool", "breakpoint on a deferred tool"])
async def test_our_own_400_fails_the_call_and_does_not_switch_the_feature_off(settings, caplog, message):
    caplog.set_level(logging.WARNING, logger="pincer.llm.capabilities")
    async with ScriptedAnthropic(settings, [Reject(400, message), ([text("ok")], "end_turn")]) as llm:
        with pytest.raises(LLMError, match="400"):
            await llm.provider.complete([user("alpha", "t5")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN)
        await llm.provider.complete([user("alpha", "t5")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN)

    assert len(llm.requests) == 2  # no retry of the rejected one
    assert BETA in betas(llm, 0) and roles(llm.requests[0]) == ["user", "system"]  # precondition: deferred
    assert BETA in betas(llm, 1) and roles(llm.requests[1]) == ["user", "system"]  # and still deferred afterwards
    assert endpoint_capabilities(settings, "anthropic").tool_changes
    assert SWITCHES.listed() == [] and caplog.records == []


BINDING = "thinking-binding-controls-2026-08-01"
COMPACTION = "compact-2026-09-04"


@pytest.mark.parametrize(
    ("rejected", "retry_betas", "log_features"),
    [
        ((BETA,), {BINDING}, ["tool-changes"]),
        ((BINDING,), {BETA}, ["drop-block"]),
        ((BETA, BINDING), set(), ["drop-block", "tool-changes"]),
    ],
    ids=["tool changes only", "binding only", "both in one answer"],
)
async def test_each_beta_is_switched_off_on_its_own_and_one_answer_costs_one_retry(
    settings, caplog, rejected, retry_betas, log_features
):
    caplog.set_level(logging.WARNING, logger="pincer.llm.capabilities")
    script = [Reject(400, unknown_beta(*rejected)), ([text("ok")], "end_turn")]
    async with ScriptedAnthropic(settings, script) as llm:
        await llm.provider.complete([user("alpha", "t5")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN)

    assert betas(llm, 0) == {BETA, BINDING}  # precondition: the first try carried both
    assert len(llm.requests) == 2  # one retry however many betas were named
    assert betas(llm, 1) - {""} == retry_betas
    assert ("thinking" in llm.requests[1] and "block_binding" in json.dumps(llm.requests[1]["thinking"])) == (
        BINDING in retry_betas
    )
    assert (roles(llm.requests[1]) == ["user", "system"]) == (BETA in retry_betas)
    assert sorted(s.feature for s in SWITCHES.listed()) == log_features
    assert len([r for r in caplog.records]) == len(log_features)  # one line per feature


BINDING_REJECTED = "thinking.block_binding: Extra inputs are not permitted"
HEADER_STRIPPED = f"messages.1.content.0: `tool_addition` blocks require anthropic-beta: {BETA}"
COMPACTION_REJECTED = "messages.0.content.0.compaction: Extra inputs are not permitted"


async def _turn(llm: ScriptedAnthropic, streamed: bool, messages: list[LLMMessage]) -> str:
    call = {"tools": KEPT, "model": SONNET, "system": "sys", "tool_plan": PLAN}
    if not streamed:
        return (await llm.provider.complete(messages, **call)).content
    events = [e async for e in llm.provider.stream_turn(messages, **call)]
    return "".join(e.text for e in events if e.text)


@pytest.mark.parametrize("streamed", [False, True], ids=["complete", "stream_turn"])
async def test_a_gateway_that_strips_the_beta_header_answers_the_first_message_in_list_mode(settings, caplog, streamed):
    """The gateway rejects field by field: the binding field first, then (the retry still being deferred) the
    addition. Every rejection that changes what the endpoint takes is retried inside the call, so the user's message
    is answered and each feature is logged once."""
    caplog.set_level(logging.WARNING, logger="pincer.llm.capabilities")
    script = [Reject(400, BINDING_REJECTED), Reject(400, HEADER_STRIPPED), ([text("ok")], "end_turn")]
    async with ScriptedAnthropic(settings, script) as llm:
        answer = await _turn(llm, streamed, [user("alpha", "t5", "t6")])

    assert betas(llm, 0) == {BETA, BINDING}  # precondition: the first try carried both
    assert betas(llm, 1) == {BETA} and roles(llm.requests[1]) == ["user", "system"]  # precondition: still deferred
    assert answer == "ok"  # the user gets an answer
    assert len(llm.requests) == 3
    last = llm.requests[2]
    assert roles(last) == ["user"] and betas(llm, 2) - {""} == set()
    assert [t["name"] for t in last["tools"]] == [t["name"] for t in KEPT]  # the kept list, not the registry
    assert sorted(s.feature for s in SWITCHES.listed()) == ["drop-block", "tool-changes"]
    assert [r.levelno for r in caplog.records] == [logging.WARNING] * 2  # one line per feature


@pytest.mark.parametrize("streamed", [False, True], ids=["complete", "stream_turn"])
async def test_a_history_with_a_compaction_block_costs_a_third_retry_not_a_failed_message(settings, caplog, streamed):
    caplog.set_level(logging.WARNING, logger="pincer.llm.capabilities")
    block = {"type": "compaction", "content": "S-UMMARY", "signature": "SIG"}
    summary = LLMMessage(
        role=MessageRole.SYSTEM,
        content="[Previous conversation summary]\nS-UMMARY",
        raw=[block],
        wire=f"anthropic:{SONNET}",
    )
    history = [summary, LLMMessage(role=MessageRole.ASSISTANT, content="Reply 1"), user("beta", "t5")]
    script = [
        Reject(400, BINDING_REJECTED),
        Reject(400, HEADER_STRIPPED),
        Reject(400, COMPACTION_REJECTED),
        ([text("ok")], "end_turn"),
    ]
    async with ScriptedAnthropic(settings, script) as llm:
        answer = await _turn(llm, streamed, history)

    assert {COMPACTION, BETA, BINDING} <= betas(llm, 0)  # precondition: all three went out together
    assert answer == "ok" and len(llm.requests) == 4
    assert betas(llm, 3) - {""} == set()
    assert llm.requests[3]["messages"][0]["content"][0]["type"] == "text"  # the stored summary, as text
    assert sorted(s.feature for s in SWITCHES.listed()) == ["drop-block", "server-compaction", "tool-changes"]
    assert len(caplog.records) == 3


async def test_a_compaction_on_a_gateway_that_strips_the_beta_header_is_asked_again_in_list_mode(settings, caplog):
    """The compaction call walks the same way down, so the Compactor gets its summary now and not after a later turn."""
    caplog.set_level(logging.WARNING, logger="pincer.llm.capabilities")
    script = [Reject(400, BINDING_REJECTED), Reject(400, HEADER_STRIPPED), ([compaction("S-UMMARY")], "compaction")]
    async with ScriptedAnthropic(settings, script) as llm:
        response = await llm.provider.compact(
            [user("alpha", "t5", "t6")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN
        )

    assert betas(llm, 0) == {COMPACTION, BETA, BINDING}  # precondition: the first try was deferred and bound
    assert response.stop_reason == "compaction" and response.raw[0]["content"] == "S-UMMARY"
    assert len(llm.requests) == 3
    assert betas(llm, 2) == {COMPACTION} and roles(llm.requests[2]) == ["user"]  # the compaction beta stays
    assert "compaction" in json.dumps(llm.raw_requests[2])  # and so does the parameter that asks for it
    assert sorted(s.feature for s in SWITCHES.listed()) == ["drop-block", "tool-changes"]
    assert len(caplog.records) == 2


async def test_a_compaction_the_endpoint_cannot_do_is_not_asked_again(settings):
    """When the compaction beta itself goes, there is nothing left to ask: the call fails and the Compactor uses
    the summary model."""
    script = [Reject(400, unknown_beta(COMPACTION)), ([compaction("never")], "compaction")]
    async with ScriptedAnthropic(settings, script) as llm:
        with pytest.raises(LLMError, match="400"):
            await llm.provider.compact([user("alpha")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN)

    assert len(llm.requests) == 1
    assert not endpoint_capabilities(settings, "anthropic").server_compaction


@pytest.mark.parametrize("method", ["complete", "stream_turn", "compact"])
async def test_a_call_is_asked_again_at_most_once_per_feature_whatever_learning_claims(settings, monkeypatch, method):
    """The retry loops end by their own count, not by trusting `learn_from_error`: a stub that always claims a change
    gets the first try and one retry per feature, then the rejection is raised like any other."""
    monkeypatch.setattr("pincer.llm.anthropic_common.learn_from_error", lambda *_a: True)
    tries = len(Feature) + 1
    script = [Reject(400, "scripted rejection")] * (tries + 3)  # more than the bound: an unbounded loop is not cut
    async with ScriptedAnthropic(settings, script) as llm:
        call = {"tools": KEPT, "model": SONNET, "system": "sys", "tool_plan": PLAN}
        with pytest.raises(LLMError, match="400"):
            if method == "stream_turn":
                _ = [e async for e in llm.provider.stream_turn([user("alpha", "t5")], **call)]
            else:
                await getattr(llm.provider, method)([user("alpha", "t5")], **call)

    assert len(llm.requests) == tries


async def test_an_endpoint_that_keeps_rejecting_the_same_thing_fails_the_call_after_one_retry(settings):
    """The loop ends where nothing new was learned: a rejection that switches nothing off is not retried."""
    script = [Reject(400, BINDING_REJECTED), Reject(400, BINDING_REJECTED), ([text("never")], "end_turn")]
    async with ScriptedAnthropic(settings, script) as llm:
        with pytest.raises(LLMError, match="400"):
            await llm.provider.complete([user("alpha", "t5")], tools=KEPT, model=SONNET, system="sys", tool_plan=PLAN)

    assert len(llm.requests) == 2


async def test_a_stored_compaction_block_keeps_its_beta_when_tool_changes_are_switched_off(settings):
    block = {"type": "compaction", "content": "S-UMMARY", "signature": "SIG"}
    summary = LLMMessage(
        role=MessageRole.SYSTEM,
        content="[Previous conversation summary]\nS-UMMARY",
        raw=[block],
        wire=f"anthropic:{SONNET}",
    )
    script = [Reject(400, unknown_beta(BETA)), ([text("ok")], "end_turn")]
    async with ScriptedAnthropic(settings, script) as llm:
        await llm.provider.complete(
            [summary, LLMMessage(role=MessageRole.ASSISTANT, content="Reply 1"), user("beta", "t5")],
            tools=KEPT,
            model=SONNET,
            system="sys",
            tool_plan=PLAN,
        )

    assert {COMPACTION, BETA} <= betas(llm, 0)  # precondition: the block and the deferral went out together
    assert COMPACTION in betas(llm, 1) and BETA not in betas(llm, 1)
    assert llm.requests[1]["messages"][0]["content"][0]["type"] == "compaction"


async def test_a_rejected_beta_is_handled_inside_the_leaf_and_never_fails_over(settings):
    from pincer.llm.router import LLMRouter

    class Failover(BaseLLMProvider):
        calls = 0

        async def complete(self, messages=None, **kwargs):  # type: ignore[override]
            Failover.calls += 1
            return LLMResponse(content="from the failover")

        async def close(self) -> None:
            return None

    configured = settings.model_copy(update={"fallback_providers": ["other"], "anthropic_model": SONNET})
    script = [Reject(400, unknown_beta(BETA)), ([text("ok")], "end_turn")]
    async with ScriptedAnthropic(configured, script) as llm:
        router = LLMRouter.__new__(LLMRouter)
        router._settings = configured
        router._pool = {"anthropic": llm.provider, "other": Failover()}
        router._on_demand = {}
        assert router.defers_tools() is True  # precondition: the router answers for a deferring primary

        response = await router.complete([user("alpha", "t5")], tools=KEPT, tool_plan=PLAN)

    assert response.content == "ok" and Failover.calls == 0  # the primary answered, on its second try
    assert len(llm.requests) == 2 and roles(llm.requests[1]) == ["user"]
    assert router.defers_tools() is False  # and the next turn of the agent builds no plan
