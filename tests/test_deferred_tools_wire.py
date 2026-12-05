"""Deferred tools on the Anthropic wire, at the provider (initiative sdk-upgrade-deferred-tools, slice 7).

On `anthropic` with an allow-listed model, a request that carries a `ToolPlan` declares every registered tool
in registry order (the non-core ones deferred), and the tools each message surfaced arrive as system-role
`tool_addition` messages placed after it. The tests call the provider with messages and a plan and read the
request body that went over the wire; the agent's side is in `test_deferred_tools_agent.py`.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from anthropic_sse import ScriptedAnthropic, text
from openai_wire import ScriptedOpenAI, chat_completions_settings

from pincer.llm.base import BaseLLMProvider, LLMMessage, LLMResponse, MessageRole, StreamTurnEvent, ToolPlan

SONNET = "claude-sonnet-5-5"
DEFAULT_TOOL = "t0"
MEMORY_TOOL = "sqlite_vec_memory__store"
NAMES = [f"t{i}" for i in range(10)] + [MEMORY_TOOL, "google__get_message"]  # the last one is deferred
REGISTRY = [{"name": n, "description": f"{n} tool", "input_schema": {"type": "object"}} for n in NAMES]
CORE = frozenset({DEFAULT_TOOL, MEMORY_TOOL})
PLAN = ToolPlan(registry=REGISTRY, core=CORE)
KEPT = [s for s in REGISTRY if s["name"] in {DEFAULT_TOOL, "t5", "t6", MEMORY_TOOL}]  # a conversation's list
ONE_HOUR = {"type": "ephemeral", "ttl": "1h"}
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


async def test_the_one_hour_breakpoint_sits_on_the_last_tool_that_is_not_deferred(settings):
    llm = await ask(settings, [user("alpha", "t5")])

    [request] = llm.requests
    assert request["tools"][-1]["name"] == "google__get_message"
    assert request["tools"][-1].get("defer_loading")  # precondition: the registry ends on a deferred tool
    marked = [t["name"] for t in request["tools"] if "cache_control" in t]
    assert marked == [MEMORY_TOOL]  # the API answers 400 to a breakpoint on a deferred tool
    assert next(t for t in request["tools"] if t["name"] == MEMORY_TOOL)["cache_control"] == ONE_HOUR
    assert request["system"][0]["cache_control"] == ONE_HOUR
    assert request["cache_control"] == {"type": "ephemeral"}


async def test_a_plan_with_no_core_tool_puts_no_breakpoint_on_the_tools_and_keeps_the_others(settings):
    llm = await ask(settings, [user("alpha", "t5")], plan=ToolPlan(registry=REGISTRY, core=frozenset()))

    [request] = llm.requests
    assert all(t.get("defer_loading") for t in request["tools"])  # precondition: nothing is declared normally
    assert not any("cache_control" in t for t in request["tools"])
    assert request["system"][0]["cache_control"] == ONE_HOUR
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


async def test_the_default_stream_hands_the_plan_to_complete_only_when_there_is_one():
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
    assert "tool_plan" not in without


@pytest.mark.parametrize(
    ("model", "expected"),
    [(None, True), (SONNET, True), ("claude-sonnet-5", False), ("claude-haiku-4-5", False)],
)
def test_the_anthropic_leaf_defers_tools_on_an_allow_listed_model(settings, model, expected):
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    leaf = AnthropicCompatibleProvider(settings.model_copy(update={"anthropic_model": SONNET}), "anthropic")

    assert leaf.defers_tools(model) is expected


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

        def defers_tools(self, model: str | None = None) -> bool:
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
    # a provider that never heard of plans is not given the keyword
    assert "tool_plan" not in complete_without
    assert "tool_plan" not in stream_without
