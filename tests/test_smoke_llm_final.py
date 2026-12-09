"""Tests for the final measurement of scripts/smoke_llm.py (sdk-upgrade-deferred-tools, slice 11).

The cost baseline of slice 1 is run again on the finished branch, where a conversation above the tool cap
declares every tool once and surfaces its picks through addition messages. The agent, the selector, the
compactor and the provider are real; the API is scripted, so nothing reaches the network.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, cast

import httpx
import httpx2
import pytest
from anthropic_sse import Reject, ScriptedAnthropic, compaction, serve_anthropic, text, thinking, tool_use
from openai_wire import serve_openai
from pydantic import SecretStr
from test_smoke_llm_baseline import CountingTransport, FakeMcp, _usage, fake_tokens
from test_smoke_llm_checks import _VOICE, FakeBuild
from test_smoke_llm_checks import _settings as _smoke_settings
from tool_index_fakes import Index

from pincer.config.pricing import PriceTable, load_price_table
from pincer.core.agent import Agent
from pincer.core.compaction import Compactor, ServerCompaction
from pincer.llm.openai_common import OpenAICompatibleProvider
from pincer.tools.registry import ToolRegistry
from pincer.tools.selection import ToolSelector

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "smoke_llm.py"
SONNET = "claude-sonnet-5-5"
WEATHER = "openweathermap__get_current_weather"
MEMORY_TOOL = "memory__recall"
# t9 is first in the registry and NOT core: the nonce must skip it. t0 is the default tool, the first core tool.
NAMES = ["t9", "t0", "t1", "t2", "t3", "t4", "t5", "t6", "t7", "t8", WEATHER, MEMORY_TOOL, "t10"]
BETA = "inline-tools-2026-09-15"
REFUSAL = "messages.1.content.0: tool_addition/tool_removal references unknown tool '{}'"
ADDITION_TOKENS = 20  # what the fake token counter charges for one tool_addition block


class NetworkUsed(AssertionError):
    pass


def _no_network(*args: Any, **kwargs: Any) -> Any:
    raise NetworkUsed("a real HTTP transport was used")


@pytest.fixture(autouse=True)
def _guard_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _no_network)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _no_network)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _no_network)
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", _no_network)


@pytest.fixture(autouse=True)
def _restore_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PINCER_DATABASE_URL", "PINCER_MAX_TOKENS"):
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)


@pytest.fixture(scope="module")
def smoke() -> Any:
    spec = importlib.util.spec_from_file_location("smoke_llm_final_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def prices(tmp_path: Path) -> PriceTable:
    config = tmp_path / "pricing"
    config.mkdir()
    (config / "pincer.toml").write_text((_SCRIPT.parents[1] / "pincer.toml").read_text())
    return load_price_table(config)


@pytest.fixture
def deferred_settings(settings):
    """Anthropic only, on Sonnet 5.5; seven tools at most, three kept free: a fresh list holds four. The registry
    has thirteen, so every conversation is above the cap and deferred."""
    assert settings.default_provider == "anthropic"
    return settings.model_copy(
        update={
            "anthropic_model": SONNET,
            "default_model": SONNET,
            "tool_selection_max": 7,
            "tool_selection_headroom": 3,
            "tool_selection_default": ["t0"],
            "memory_mcp_server": "memory",
            "reasoning_effort": "medium",
            "thinking": "adaptive",
            # The tests below price requests and pin markers as 1-hour writes (the probe's worst-case arithmetic,
            # the layout's markers, the recorded meta); the 5-minute default of the setting is pinned in
            # test_anthropic_caching.py
            "prompt_cache_ttl": "1h",
        }
    )


class WordIndex(Index):
    """A tool index that ranks by the turn's words: Lviv talk picks t5 and t6, the weather picks the weather tool."""

    async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        result = await super().call_tool(name, args)
        if name == "tool_index_search":
            query = args["query"].lower()
            picks = [WEATHER] if "weather" in query else ["t5", "t6"] if "lviv" in query else []
            result.structured_content["results"] = [{"name": n, "distance": 0.1} for n in picks]
        return result


class Memory(FakeMcp):
    """The memory MCP server as the census and the selector see it, with a tool index."""

    def __init__(self, index: Index | None = None) -> None:
        super().__init__(
            [{"name": "memory", "enabled": True, "connected": True, "tool_count": 1}], {"memory": [MEMORY_TOOL]}
        )
        self.index = index or WordIndex()

    async def get_session(self, name: str) -> Index:
        return self.index


class Transport(CountingTransport):
    """The scripted API plus a token counter that refuses what the real one refuses: an addition that names a
    tool the body does not declare."""

    fixed: int | None = None  # a token count to answer every count with (the cache probe's gate counts a prompt)

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/count_tokens"):
            body = json.loads(request.content)
            declared = {t["name"] for t in body.get("tools") or []}
            for message in body["messages"]:
                for block in message["content"] if isinstance(message["content"], list) else []:
                    if block.get("type") == "tool_addition" and block["tool"]["name"] not in declared:
                        self.bodies.append(body)
                        unknown = block["tool"]["name"]
                        error = {
                            "type": "error",
                            "error": {
                                "type": "invalid_request_error",
                                "message": REFUSAL.format(unknown),
                            },
                        }
                        return httpx2.Response(400, json=error)
            self.bodies.append(body)
            tokens = fake_tokens(body) + ADDITION_TOKENS * _additions(body) if self.fixed is None else self.fixed
            return httpx2.Response(200, json={"input_tokens": tokens})
        return await super().__call__(request)


def _additions(body: dict[str, Any]) -> int:
    """The tool_addition blocks in a request body."""
    return sum(
        1
        for message in body["messages"]
        for block in (message["content"] if isinstance(message["content"], list) else [])
        if block.get("type") == "tool_addition"
    )


def _registry(names: list[str] | None = None) -> ToolRegistry:
    registry = ToolRegistry()
    for name in names or NAMES:

        async def handler() -> str:
            return "REAL HANDLER RAN"

        registry.register(name=name, description=f"{name} tool", handler=handler)
    return registry


async def _core(smoke, settings, llm: ScriptedAnthropic, session_manager, cost_tracker, *, mcp=None, compactor=None):
    counting = Transport(llm)
    serve_anthropic(llm.provider, counting)
    llm.counts = counting.bodies  # type: ignore[attr-defined]
    mcp = mcp or Memory()
    registry = _registry()
    agent = Agent(settings, llm.provider, session_manager, cost_tracker, registry, compactor=compactor)
    agent.tool_selector = ToolSelector(cast("Any", mcp), settings)

    async def close() -> None:
        return None

    return smoke.BaselineCore(agent=agent, tools=registry, mcp_manager=mcp, close=close)


def _chain(*, first_blocks=None, steps=None):
    """A conversation whose every request reads the whole previous prompt, as a cache that works does: request 1
    writes 4,712 tokens (4,000 at 1h, 700 at 5m, 12 uncached); each later one reads the previous prompt and writes
    100 more."""
    steps = steps or [
        (first_blocks or [text("Opera, the market, the old town.")], "end_turn"),
        ([text("The old town.")], "end_turn"),
        ([tool_use("tu_1", WEATHER, {"city": "Kyiv"})], "tool_use"),
        ([text("4C and light rain in Kyiv.")], "end_turn"),
        ([text("That is cold for now.")], "end_turn"),
        ([text("We planned Lviv, then checked Kyiv's weather.")], "end_turn"),
    ]
    scripted: list[Any] = []
    prompt = 0
    for number, (blocks, stop) in enumerate(steps):
        usage = (
            _usage(w5=700, w1=4000, out=40, uncached=12)
            if number == 0
            else _usage(w5=100, read=prompt, out=30, uncached=20)
        )
        prompt = (
            sum(usage[k] for k in ("input_tokens", "cache_read_input_tokens")) + usage["cache_creation_input_tokens"]
        )
        scripted.append((blocks, stop, usage))
    return scripted


_CONVERSATION = _chain()


async def _run(smoke, settings, scripted, session_manager, cost_tracker, prices, *, nonce="n0nce", gate=None, **kw):
    async with ScriptedAnthropic(settings, scripted) as llm:
        core = await _core(smoke, settings, llm, session_manager, cost_tracker)
        baseline = await smoke.run_baseline(
            core,
            settings,
            gate=gate or smoke.RequestGate(30, 5.0),
            nonce=nonce,
            prices=prices,
            emit=lambda _line: None,
            **kw,
        )
    return baseline, llm


# ── 1. The tracer: a baseline on the deferred wire ───────────────────────────────────────────────────────────


async def test_a_baseline_on_the_deferred_wire_declares_every_tool_once_with_the_nonce_on_a_core_tool(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    baseline, llm = await _run(smoke, deferred_settings, _CONVERSATION, session_manager, cost_tracker, prices)

    assert len(baseline.requests) == 6  # precondition: the whole conversation ran
    first = llm.requests[0]
    # preconditions: it was a deferred request (every tool declared, most of them deferred) with the beta
    assert [t["name"] for t in first["tools"]] == NAMES
    deferred = {t["name"] for t in first["tools"] if t.get("defer_loading")}
    assert deferred == set(NAMES) - {"t0", MEMORY_TOOL}
    assert BETA in llm.headers[0]["anthropic-beta"]
    # the property: the nonce is on the first CORE tool, not on t9 (first in the registry, but deferred)
    for request in llm.requests:
        carriers = [t["name"] for t in request["tools"] if "n0nce" in t["description"]]
        assert carriers == ["t0"]
    assert baseline.cold is True


# ── 3. The split of a deferred request 1 ─────────────────────────────────────────────────────────────────────


async def test_the_token_split_of_a_deferred_request_counts_the_user_message_alone_and_the_additions_apart(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    baseline, llm = await _run(smoke, deferred_settings, _CONVERSATION, session_manager, cost_tracker, prices)

    split, sent = baseline.split, llm.requests[0]
    assert split is not None  # precondition: the counts were taken (the fake API refuses a bare addition)
    added = _additions(sent)
    assert added > 0  # precondition: request 1 carried additions
    assert split.additions_tokens == ADDITION_TOKENS * added
    # what request 1 really carried is the count with the additions; the counted-vs-billed difference uses it
    assert split.with_additions == split.full + split.additions_tokens
    assert baseline.reconciliation == split.with_additions - 4712  # 12 + 700 + 4000 + 0 billed
    # every piece but the last is the user message alone, counted under the beta that models deferral
    bare = [b for b in llm.counts if _additions(b) == 0]
    assert len(bare) == len(llm.counts) - 1


# ── 2. What each request record says about its layout ────────────────────────────────────────────────────────


async def test_a_request_record_says_whether_the_reply_thought_and_how_the_request_was_laid_out(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    scripted = _chain(first_blocks=[thinking("Weigh the stops.", "SIG-1"), text("Opera.")])
    baseline, llm = await _run(smoke, deferred_settings, scripted, session_manager, cost_tracker, prices)

    first, second = baseline.requests[0], baseline.requests[1]
    assert len(baseline.requests) == 6  # precondition: the whole conversation ran
    assert (first.thinking_blocks, second.thinking_blocks) == (1, 0)  # only the first reply thought
    assert first.tools_deferred == len(NAMES) - 2  # all but the default tool and the memory tool
    assert first.additions == _additions(llm.requests[0]) > 0
    assert BETA in first.betas


# ── 4-8. The targets of D7, judged against the baseline ──────────────────────────────────────────────────────

# Slice 1's baseline (raw usage and costs from its JSON): request 1 and the five-turn total
REFERENCE = {
    "requests": [
        {
            "turn": 1,
            "cost_usd": 0.208109,
            "usage": {
                "input_tokens": 4,
                "cache_write_5m_tokens": 230,
                "cache_write_1h_tokens": 51624,
                "cache_read_tokens": 0,
                "output_tokens": 103,
            },
        }
    ],
    "total_cost": 0.240572,
}


def _rec(smoke, prices, turn, *, w5=0, w1=0, read=0, out=100, uncached=0, called=(), dropped=0, thought=0, **kw):
    usage = smoke.TokenUsage(uncached, w5, w1, read, out)
    fields: dict[str, Any] = {
        "tools_deferred": 11,
        "betas": (BETA,),
        "tools_sha256": "tools",
        "system_sha256": "system",
    } | kw
    return smoke.RequestRecord(
        turn=turn,
        usage=usage,
        cost_usd=prices.cost("anthropic", SONNET, usage),
        tools_called=tuple(called),
        stop_reason="end_turn",
        thinking_dropped=dropped,
        raw_usage={},
        tools_count=13,
        thinking_blocks=thought,
        **fields,
    )


def _final(smoke, prices, *, first=None, turns=(1, 2, 3, 3, 4, 5), **kw):
    """A passing deferred run: request 1 writes 12,000 tokens at 1h and 1,000 at 5m, every later request reads
    the whole previous prompt and writes 200."""
    first = first or _rec(smoke, prices, 1, w1=12_000, w5=1_000, out=100, **kw)
    requests = [first]
    for n, turn in enumerate(turns[1:], start=1):
        called = (WEATHER,) if n == 2 else ()
        requests.append(
            _rec(smoke, prices, turn, read=requests[-1].usage.prompt_tokens, w5=200, out=80, called=called, **kw)
        )
    return smoke.Baseline(requests=requests)


def _check(verdict, name):
    found = [c for c in verdict.checks if c.name == name]
    assert len(found) == 1, f"no check named {name!r} in {[c.name for c in verdict.checks]}"
    return found[0]


def test_a_good_deferred_run_meets_every_target(smoke, prices):
    verdict = smoke.final_verdicts(_final(smoke, prices), REFERENCE, prices)

    assert verdict.invalid == ""
    assert [c.name for c in verdict.checks if c.decisive] == [
        "first request",
        "five-turn total",
        "topic change",
        "thinking dropped",
        "stable prefix",
    ]
    assert _check(verdict, "first request").passed is True
    assert _check(verdict, "five-turn total").passed is True
    assert _check(verdict, "topic change").passed is True
    assert _check(verdict, "stable prefix").passed is True


# request 1 costs $0.0505 + out x $10/MTok; a quarter of the baseline's $0.208109 is $0.052027
@pytest.mark.parametrize(("out", "passed"), [(150, True), (153, False)])
def test_the_first_request_must_cost_a_quarter_of_the_baseline_or_less(smoke, prices, out, passed):
    first = _rec(smoke, prices, 1, w1=12_000, w5=1_000, out=out)  # 48,000 + 2,500 + out x 10 (micro-dollars)
    assert first.cost_usd == pytest.approx((50_500 + out * 10) / 1e6)  # precondition on the arithmetic

    check = _check(smoke.final_verdicts(_final(smoke, prices, first=first), REFERENCE, prices), "first request")

    assert check.passed is passed
    assert "25.0%" in check.detail and "$0.052027" in check.detail


def test_the_five_turns_must_cost_half_of_the_baseline_or_less(smoke, prices):
    # later requests that each write the whole 13,000-token prompt again at 1h: $0.052 each, far over $0.120286
    costly = [_rec(smoke, prices, n, w1=13_000, out=80, read=0) for n in (2, 3, 3, 4, 5)]
    run = smoke.Baseline(requests=[_final(smoke, prices).requests[0], *costly])
    assert run.total_cost > 0.120286  # precondition

    check = _check(smoke.final_verdicts(run, REFERENCE, prices), "five-turn total")

    assert check.passed is False
    assert "$0.240572" in check.detail and "50.0%" in check.detail


def test_a_run_of_fewer_than_five_turns_does_not_judge_the_total(smoke, prices):
    run = _final(smoke, prices, turns=(1,))

    verdict = smoke.final_verdicts(run, REFERENCE, prices)

    check = _check(verdict, "five-turn total")
    assert check.passed is None and check.decisive is False and "1 of 5 turns" in check.detail
    assert _check(verdict, "topic change").decisive is False  # turn 3 was not run either


@pytest.mark.parametrize("called", [(), ("t4",)], ids=["no tool", "another tool"])
def test_the_topic_change_turn_must_call_the_weather_tool(smoke, prices, called):
    run = _final(smoke, prices)
    run.requests[2] = _rec(smoke, prices, 3, read=run.requests[1].usage.prompt_tokens, w5=200, called=called)

    check = _check(smoke.final_verdicts(run, REFERENCE, prices), "topic change")

    assert check.passed is False
    assert "openweathermap__" in check.detail


def test_a_dropped_thinking_block_fails_the_run_whatever_else_is_true(smoke, prices):
    run = _final(smoke, prices, thought=1)
    run.requests[3] = _rec(smoke, prices, 3, read=run.requests[2].usage.prompt_tokens, w5=200, dropped=2, thought=1)

    verdict = smoke.final_verdicts(run, REFERENCE, prices)

    assert _check(verdict, "thinking dropped").passed is False
    assert verdict.verdict == "MISSED" and verdict.exit_code == 3


def test_zero_dropped_blocks_prove_nothing_when_no_reply_thought(smoke, prices):
    verdict = smoke.final_verdicts(
        _final(smoke, prices, thought=0), REFERENCE, prices
    )  # nothing dropped, nothing there

    check = _check(verdict, "thinking dropped")
    assert check.passed is None and "no reply carried a thinking block" in check.detail  # unproven, never a pass
    assert verdict.verdict == "UNPROVEN" and verdict.exit_code == 4


def test_zero_dropped_blocks_pass_when_replies_thought(smoke, prices):
    verdict = smoke.final_verdicts(_final(smoke, prices, thought=1), REFERENCE, prices)

    assert _check(verdict, "thinking dropped").passed is True
    assert verdict.verdict == "MET" and verdict.exit_code == 0


def test_a_request_that_wrote_the_cached_prefix_again_fails_and_names_itself(smoke, prices):
    run = _final(smoke, prices, thought=1)
    previous = run.requests[2].usage.prompt_tokens
    # request 4 read only the tools (5,000 tokens) and wrote the rest of the old prompt again
    run.requests[3] = _rec(smoke, prices, 3, read=5_000, w5=previous - 5_000 + 200, thought=1)

    check = _check(smoke.final_verdicts(run, REFERENCE, prices), "stable prefix")

    assert check.passed is False
    assert "request 4" in check.detail and "request 5" not in check.detail


@pytest.mark.parametrize("changed", [{"system_sha256": "other"}, {"tools_sha256": "other"}])
def test_a_changed_system_prompt_or_tool_list_breaks_the_prefix_even_when_the_reads_look_fine(smoke, prices, changed):
    run = _final(smoke, prices, thought=1)
    reads = run.requests[0].usage.prompt_tokens
    run.requests[1] = _rec(smoke, prices, 2, read=reads, w5=200, thought=1, **changed)

    check = _check(smoke.final_verdicts(run, REFERENCE, prices), "stable prefix")

    assert check.passed is False and "request 2" in check.detail


def test_a_normal_tail_write_is_not_a_rewrite(smoke, prices):
    run = _final(smoke, prices, thought=1)
    assert all(r.usage.cache_write_5m_tokens == 200 for r in run.requests[1:])  # precondition: every one wrote 200

    assert smoke.stable_prefix(run.requests[0], run.requests[1]) is True
    assert _check(smoke.final_verdicts(run, REFERENCE, prices), "stable prefix").passed is True


@pytest.mark.parametrize(
    ("mutate", "why"),
    [
        (lambda r: r.requests.clear(), "no request"),
        (lambda r: setattr(r, "refused", "spend cap of $0.15 reached"), "stopped early"),
        (lambda r: r.requests.__setitem__(0, _warm_first(r)), "not a cold start"),
        (lambda r: setattr(r.requests[0], "tools_deferred", 0), "not sent in deferred mode"),
        (lambda r: setattr(r.requests[0], "betas", ()), "not sent in deferred mode"),
    ],
    ids=["empty", "refused", "warm", "list mode", "no beta"],
)
def test_a_run_that_is_not_a_cold_deferred_one_is_invalid_and_judged_on_nothing(smoke, prices, mutate, why):
    run = _final(smoke, prices, thought=1)
    mutate(run)

    verdict = smoke.final_verdicts(run, REFERENCE, prices)

    assert why in verdict.invalid and verdict.checks == []
    assert verdict.verdict == "INVALID" and verdict.exit_code == 1


def _warm_first(run):
    first = run.requests[0]
    first.usage = type(first.usage)(0, 0, 1_000, 12_000, 100)
    return first


# ── 9. The free preflight: the topic-change tool must be reachable before anything is paid ─────────────────


class SilentIndex(WordIndex):
    """An index that ranks nothing for any query."""

    async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        result = await Index.call_tool(self, name, args)
        if name == "tool_index_search":
            result.structured_content["results"] = []
        return result


class UnreachableMemory(Memory):
    """A memory server that is not connected: the index cannot be reached."""

    async def get_session(self, name: str) -> Index:
        raise ValueError(f"server {name!r} is not connected")


async def _refused_run(smoke, settings, session_manager, cost_tracker, prices, mcp):
    async with ScriptedAnthropic(settings, []) as llm:  # nothing is scripted: any request fails the test
        core = await _core(smoke, settings, llm, session_manager, cost_tracker, mcp=mcp)
        with pytest.raises(smoke.BaselineRefused) as refused:
            await smoke.run_baseline(
                core,
                settings,
                gate=smoke.RequestGate(30, 5.0),
                nonce="n0nce",
                prices=prices,
                emit=lambda _line: None,
                warmup_s=0.2,
            )
    return refused.value, llm


async def test_a_run_whose_tool_index_never_becomes_ready_is_refused_before_any_request(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    error, llm = await _refused_run(
        smoke, deferred_settings, session_manager, cost_tracker, prices, UnreachableMemory()
    )

    assert "tool index" in str(error) and "not connected" in str(error)
    assert llm.requests == [] and llm.counts == []  # not one request, paid or counted


async def test_a_run_whose_topic_change_would_not_surface_the_weather_tool_is_refused_with_the_numbers(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    memory = Memory(SilentIndex())
    error, llm = await _refused_run(smoke, deferred_settings, session_manager, cost_tracker, prices, memory)

    message = str(error)
    assert "openweathermap__" in message and "turn 3" in message
    assert "4 tools" in message  # the fresh list of turn 1 (seven at most, three kept free)
    assert llm.requests == []


async def test_a_ready_index_is_reported_with_what_the_topic_change_surfaces(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    baseline, _ = await _run(smoke, deferred_settings, _CONVERSATION, session_manager, cost_tracker, prices)

    check = baseline.selection
    assert check is not None and check.applies and check.ready  # preconditions
    assert check.found is True and check.surfaced == (WEATHER,)  # an append to turn 1's list, not a fresh list
    assert check.fresh == 4


# ── 10. The command line: a judged run, a shorter run, a run at the 5-minute lifetime ───────────────────────


class DeferredCoreBuilder:
    """`build_core=` for the script: a real deferred-mode agent over the scripted API."""

    def __init__(self, smoke, scripted, settings, session_manager, cost_tracker) -> None:
        self.smoke, self.scripted, self.settings = smoke, scripted, settings
        self.session_manager, self.cost_tracker = session_manager, cost_tracker
        self.llm: ScriptedAnthropic | None = None
        self.asked: list[tuple[Any, ...]] = []
        self.mcp: Memory | None = None

    async def __call__(self, settings: Any, out_dir: Path, **options: Any) -> Any:
        self.asked.append((out_dir, options))
        self.llm = ScriptedAnthropic(self.settings, self.scripted)
        await self.llm.__aenter__()
        compactor = None
        if options.get("keep_compactor"):
            compactor = Compactor(
                None,
                None,
                self.cost_tracker,
                self.session_manager,
                None,
                provider="anthropic",
                is_free=False,
                at_tokens=self.settings.compact_at_tokens,
                to_tokens=self.settings.compact_to_tokens,
                server=ServerCompaction(self.settings, lambda _n, _m: self.llm.provider, lambda _n: False),
            )
        core = await _core(
            self.smoke,
            self.settings,
            self.llm,
            self.session_manager,
            self.cost_tracker,
            mcp=self.mcp,
            compactor=compactor,
        )
        close = core.close

        async def shut_down() -> None:
            await close()
            await self.llm.__aexit__(None, None, None)  # type: ignore[union-attr]

        core.close = shut_down
        return core


def _cli(smoke, monkeypatch, prices, settings, scripted, session_manager, cost_tracker):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    monkeypatch.setattr(
        smoke, "source_state", lambda repo: {"head": "abc1234", "base": "def5678", "src_identical": False}
    )
    monkeypatch.setattr(smoke, "FINAL_WARMUP_SECONDS", 0.2)
    return DeferredCoreBuilder(smoke, scripted, settings, session_manager, cost_tracker)


@pytest.fixture
def reference(tmp_path: Path) -> Path:
    path = tmp_path / "reference" / "baseline.json"
    path.parent.mkdir()
    path.write_text(json.dumps(REFERENCE))
    return path


def test_a_judged_run_prints_each_target_saves_them_and_exits_with_the_verdict(
    smoke, capsys, monkeypatch, tmp_path, deferred_settings, session_manager, cost_tracker, prices, reference
):
    scripted = _chain(first_blocks=[thinking("Weigh the stops.", "SIG-1"), text("Opera.")])
    builder = _cli(smoke, monkeypatch, prices, deferred_settings, scripted, session_manager, cost_tracker)
    out = tmp_path / "out"

    code = smoke.main(
        ["--cost-baseline", "--compare", str(reference), "--out-dir", str(out)],
        settings=deferred_settings,
        build_core=builder,
    )

    printed = capsys.readouterr().out
    assert code == 0, printed
    assert "final targets: MET" in printed
    for name in ("first request", "five-turn total", "topic change", "thinking dropped", "stable prefix"):
        assert f"  PASS  {name}: " in printed
    assert "selection preflight: turn 1's list holds 4 tools" in printed
    (path,) = out.glob("baseline-*.json")
    document = json.loads(path.read_text())
    assert document["final_targets"]["verdict"] == "MET"
    assert [c["name"] for c in document["final_targets"]["checks"]][0] == "first request"
    first = document["requests"][0]
    assert first["thinking_blocks"] == 1 and first["tools_deferred"] == 11 and BETA in first["betas"]
    assert document["meta"]["prompt_cache_ttl"] == "1h" and document["meta"]["tool_selection_max"] == 7


def test_a_run_with_no_thinking_exits_unproven_and_says_so(
    smoke, capsys, monkeypatch, tmp_path, deferred_settings, session_manager, cost_tracker, prices, reference
):
    builder = _cli(smoke, monkeypatch, prices, deferred_settings, _CONVERSATION, session_manager, cost_tracker)

    code = smoke.main(
        ["--cost-baseline", "--compare", str(reference), "--out-dir", str(tmp_path / "out")],
        settings=deferred_settings,
        build_core=builder,
    )

    printed = capsys.readouterr().out
    assert code == 4
    assert "final targets: UNPROVEN" in printed
    assert "  UNPROVEN  thinking dropped: " in printed and "  PASS  first request: " in printed


def test_a_run_of_one_turn_is_planned_sent_and_judged_as_one_turn(
    smoke, capsys, monkeypatch, tmp_path, deferred_settings, session_manager, cost_tracker, prices, reference
):
    monkeypatch.setattr(smoke, "FINAL_WARMUP_SECONDS", 0.2)
    code = smoke.main(["--cost-baseline", "--turns", "1", "--dry-run"], settings=deferred_settings)
    lines = [line for line in capsys.readouterr().out.splitlines() if "check=cost-baseline" in line]
    assert code == 0
    assert [line.split(" check=")[1].split(" ")[0] for line in lines][:2] == [
        "cost-baseline/turn-1",
        "cost-baseline/count-message-alone",
    ]
    assert len(lines) == 9  # one paid request, then the 8 free counts

    builder = _cli(smoke, monkeypatch, prices, deferred_settings, _CONVERSATION[:1], session_manager, cost_tracker)
    code = smoke.main(
        ["--cost-baseline", "--turns", "1", "--compare", str(reference), "--out-dir", str(tmp_path / "out")],
        settings=deferred_settings,
        build_core=builder,
    )

    printed = capsys.readouterr().out
    assert len(builder.llm.requests) == 1  # type: ignore[union-attr]
    assert "  PASS  first request: " in printed and "  SKIP  five-turn total: " in printed
    assert "1 of 5 turns" in printed


@pytest.mark.parametrize(("ttl", "marker"), [("1h", {"type": "ephemeral", "ttl": "1h"}), ("5m", {"type": "ephemeral"})])
async def test_the_cache_lifetime_setting_reaches_the_tools_and_system_breakpoints(
    smoke, deferred_settings, session_manager, cost_tracker, prices, ttl, marker
):
    settings = deferred_settings.model_copy(update={"prompt_cache_ttl": ttl})

    _, llm = await _run(smoke, settings, _CONVERSATION[:1], session_manager, cost_tracker, prices, turns=1)

    request = llm.requests[0]
    (marked,) = [t for t in request["tools"] if "cache_control" in t]
    assert marked["cache_control"] == marker and request["system"][-1]["cache_control"] == marker


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--turns", "2"], "go with --cost-baseline"),
        (["--compare", "/x.json"], "go with --cost-baseline"),
        (["--max-cost", "1"], "--max-cost goes with --cost-baseline or --cache-probe"),
        (["--cost-baseline", "--turns", "0"], "--turns must be between 1 and 5"),
        (["--cost-baseline", "--turns", "6"], "--turns must be between 1 and 5"),
    ],
)
def test_turns_and_compare_go_with_a_baseline_and_turns_stay_in_range(smoke, capsys, argv, message):
    with pytest.raises(SystemExit) as stop:
        smoke.main([*argv, "--dry-run"], settings=object())

    assert stop.value.code == 2
    assert message in capsys.readouterr().err


def test_a_reference_that_cannot_be_read_is_refused_before_anything_is_built(smoke, capsys, tmp_path):
    with pytest.raises(SystemExit) as stop:
        smoke.main(
            ["--cost-baseline", "--compare", str(tmp_path / "missing.json"), "--out-dir", str(tmp_path / "out")],
            settings=object(),
            build_core=lambda *a, **k: pytest.fail("a core was built"),
        )

    assert stop.value.code == 2
    assert "--compare: cannot use" in capsys.readouterr().err


async def test_a_run_that_stops_before_the_topic_change_only_needs_a_ready_index(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    async with ScriptedAnthropic(deferred_settings, _CONVERSATION[:2]) as llm:
        core = await _core(smoke, deferred_settings, llm, session_manager, cost_tracker, mcp=Memory(SilentIndex()))
        baseline = await smoke.run_baseline(
            core,
            deferred_settings,
            gate=smoke.RequestGate(30, 5.0),
            nonce="n0nce",
            prices=prices,
            emit=lambda _line: None,
            warmup_s=0.2,
            turns=2,  # the weather turn is not run, so its tool does not have to be offered
        )

    assert len(baseline.requests) == 2 and baseline.selection.ready  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("extra", "cap"),
    [(["--compare", "REFERENCE"], "$0.15"), ([], "$0.75"), (["--max-cost", "0.08", "--compare", "REFERENCE"], "$0.08")],
    ids=["judged", "plain", "explicit"],
)
def test_the_spend_cap_of_a_run_is_in_its_plan_and_follows_what_the_run_is(smoke, capsys, reference, extra, cap):
    argv = ["--cost-baseline", "--dry-run", *[str(reference) if a == "REFERENCE" else a for a in extra]]

    code = smoke.main(argv, settings=_settings_for_cli())

    assert code == 0
    assert f"or {cap}; nothing was sent" in capsys.readouterr().out


def _settings_for_cli():
    from test_smoke_llm_baseline import _settings

    return _settings()


# ── --selection-check: the free preflight on its own ─────────────────────────────────────────────────────────


def _selection_check(smoke, monkeypatch, prices, settings, session_manager, cost_tracker, tmp_path, memory):
    builder = _cli(smoke, monkeypatch, prices, settings, [], session_manager, cost_tracker)
    builder.mcp = memory
    return builder, ["--selection-check", "--out-dir", str(tmp_path / "out")]


def test_the_selection_check_sends_nothing_and_says_what_the_topic_change_would_get(
    smoke, capsys, monkeypatch, tmp_path, deferred_settings, session_manager, cost_tracker, prices
):
    builder, argv = _selection_check(
        smoke, monkeypatch, prices, deferred_settings, session_manager, cost_tracker, tmp_path, Memory()
    )

    code = smoke.main(argv, settings=deferred_settings, build_core=builder)

    printed = capsys.readouterr().out
    assert code == 0, printed
    assert f"selection check: turn 1's list holds 4 tools; turn 3 appends 1: {WEATHER}" in printed
    assert builder.llm.requests == [] and builder.llm.counts == []  # type: ignore[union-attr]


def test_the_selection_check_fails_when_the_weather_tool_would_not_be_offered(
    smoke, capsys, monkeypatch, tmp_path, deferred_settings, session_manager, cost_tracker, prices
):
    builder, argv = _selection_check(
        smoke, monkeypatch, prices, deferred_settings, session_manager, cost_tracker, tmp_path, Memory(SilentIndex())
    )

    code = smoke.main(argv, settings=deferred_settings, build_core=builder)

    printed = capsys.readouterr().out
    assert code == 1
    assert "no tool starting 'openweathermap__' is offered" in printed


def test_the_selection_check_has_no_dry_run(smoke, capsys):
    with pytest.raises(SystemExit):
        smoke.main(["--selection-check", "--dry-run"], settings=object())

    assert "--selection-check starts the MCP servers and sends no request: it has no dry run" in capsys.readouterr().err


# ── 11. The compaction pair: a deferred conversation, a server compaction, the next request ─────────────────

_BILLED = {  # a compaction call reports its billing in usage.iterations, the top-level counts are 0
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


@pytest.fixture
def pair_settings(deferred_settings):
    """The settings the pair needs: effort high (a reasoning turn thinks) and compaction due after any turn."""
    return deferred_settings.model_copy(
        update={"reasoning_effort": "high", "compact_at_tokens": 2000, "compact_to_tokens": 1000}
    )


def _pair_script(*, tool_changes=None, third=None, summary="SUMMARY", first_thinks=True):
    """The five responses of the pair: a thinking turn, the weather turn (a call, then its answer), the
    compaction, and the turn after it."""
    block = {**compaction(summary), **({"tool_changes": tool_changes} if tool_changes is not None else {})}
    first = [thinking("Weigh the stops.", "SIG-1"), text("A, B, C.")] if first_thinks else [text("A, B, C.")]
    steps = [
        (first, "end_turn"),
        ([tool_use("tu_1", WEATHER, {"city": "Kyiv"})], "tool_use"),
        ([text("4C and light rain in Kyiv.")], "end_turn"),
    ]
    after = third or ([text("Done.")], "end_turn", _usage(w5=300, read=3000, out=30, uncached=20))
    return [*_chain(steps=steps), ([block], "compaction", _BILLED), after]


async def _pair(
    smoke,
    settings,
    scripted,
    session_manager,
    cost_tracker,
    prices,
    *,
    mcp=None,
    gate=None,
    at_tokens=None,
    nonce="n0nce",
):
    async with ScriptedAnthropic(settings, scripted) as llm:
        compactor = Compactor(
            None,
            None,
            cost_tracker,
            session_manager,
            None,
            provider="anthropic",
            is_free=False,
            at_tokens=at_tokens or settings.compact_at_tokens,
            to_tokens=settings.compact_to_tokens,
            server=ServerCompaction(settings, lambda _name, _model: llm.provider, lambda _name: False),
        )
        core = await _core(smoke, settings, llm, session_manager, cost_tracker, mcp=mcp, compactor=compactor)
        gate = gate or smoke.RequestGate(30, 5.0)
        pair = await smoke.run_compaction_pair(
            core, settings, gate=gate, nonce=nonce, prices=prices, emit=lambda _line: None, warmup_s=0.2
        )
    return pair, llm, gate


async def test_the_pair_runs_a_deferred_conversation_compacts_it_and_sends_the_next_request(
    smoke, pair_settings, session_manager, cost_tracker, prices
):
    pair, llm, _ = await _pair(smoke, pair_settings, _pair_script(), session_manager, cost_tracker, prices)

    # preconditions: five requests went out, the fourth is the compaction, and every request before it was deferred
    assert len(llm.requests) == 5 and llm.requests[3]["compaction"] == {"type": "summarize"}
    assert [s.label for s in pair.steps] == ["turn-1", "turn-2", "turn-2-tool-result", "compaction", "turn-3"]
    assert all(s.record is not None and s.record.tools_deferred > 0 for s in pair.steps[:3])
    # the property: the block went first, one addition named what the conversation had surfaced, and it was accepted
    assert "content" in pair.block_keys and pair.tool_changes is None  # this block carries no tool_changes
    assert pair.block_first is True
    assert set(pair.surfaced_before) == {WEATHER, "t5", "t6"}  # turn 1 surfaced two tools, turn 2 the weather
    assert len(pair.additions_after) == 1 and set(pair.additions_after[0]) == set(pair.surfaced_before)
    assert pair.accepted is True and pair.rejection == ""
    verdict = smoke.pair_verdict(pair)
    assert verdict.verdict == "MET" and verdict.exit_code == 0


async def test_a_block_that_carries_tool_changes_is_reported_with_the_tools_our_addition_repeats(
    smoke, pair_settings, session_manager, cost_tracker, prices
):
    changes = [{"type": "tool_addition", "tool": {"type": "tool_reference", "name": "t5"}}]

    pair, _, _ = await _pair(
        smoke, pair_settings, _pair_script(tool_changes=changes), session_manager, cost_tracker, prices
    )

    assert pair.tool_changes == changes
    notes = "\n".join(smoke.pair_notes(pair))
    assert "the block carries tool_changes naming 1 tools" in notes
    assert "our addition names 3 tools, 1 of them also in tool_changes" in notes
    assert pair.accepted is True


async def test_a_rejection_of_the_request_after_the_block_is_reported_verbatim_and_misses(
    smoke, pair_settings, session_manager, cost_tracker, prices
):
    wording = "messages.2.content.0: tool_addition names 't5', already added by the compaction block"
    scripted = _pair_script(third=Reject(400, wording))

    pair, llm, _ = await _pair(smoke, pair_settings, scripted, session_manager, cost_tracker, prices)

    assert len(llm.requests) == 5  # precondition: the request after the block was sent, once
    assert pair.accepted is False and pair.rejection == f"HTTP 400: {wording}"
    verdict = smoke.pair_verdict(pair)
    check = next(c for c in verdict.checks if c.name == "next request accepted")
    assert check.passed is False and wording in check.detail
    assert verdict.verdict == "MISSED" and verdict.exit_code == 3


async def test_the_compaction_call_is_priced_from_its_iterations_and_counted_by_the_gate(
    smoke, pair_settings, session_manager, cost_tracker, prices
):
    pair, _, gate = await _pair(smoke, pair_settings, _pair_script(), session_manager, cost_tracker, prices)

    compact = next(s for s in pair.steps if s.label == "compaction")
    assert compact.record is not None and compact.record.usage.output_tokens == 276  # not the top-level 0
    assert compact.record.cost_usd == pytest.approx((144 * 2 + 5 * 2.5 + 1000 * 0.1 + 276 * 10) / 1e6)
    assert gate.spent == pytest.approx(sum(s.record.cost_usd for s in pair.steps if s.record))


@pytest.mark.parametrize(
    ("update", "why"),
    [({"reasoning_effort": "medium"}, "reasoning_effort"), ({"compact_at_tokens": 80_000}, "compact_at_tokens")],
)
async def test_a_pair_on_settings_that_cannot_show_the_thing_is_refused_before_any_request(
    smoke, pair_settings, session_manager, cost_tracker, prices, update, why
):
    settings = pair_settings.model_copy(update=update)

    pair, llm, _ = await _pair(smoke, settings, [], session_manager, cost_tracker, prices)

    assert why in pair.invalid and llm.requests == []
    assert smoke.pair_verdict(pair).verdict == "INVALID"


async def test_a_pair_whose_first_reply_did_not_think_is_unproven_on_thinking(
    smoke, pair_settings, session_manager, cost_tracker, prices
):
    pair, _, _ = await _pair(
        smoke, pair_settings, _pair_script(first_thinks=False), session_manager, cost_tracker, prices
    )

    verdict = smoke.pair_verdict(pair)
    assert pair.accepted is True  # precondition: everything else worked
    assert next(c for c in verdict.checks if c.name == "thinking dropped").passed is None
    assert verdict.verdict == "UNPROVEN" and verdict.exit_code == 4


async def test_a_compaction_that_returns_no_block_stops_the_pair_before_the_next_request(
    smoke, pair_settings, session_manager, cost_tracker, prices
):
    script = _pair_script()
    script[3] = ([text("no summary today")], "end_turn", _BILLED)

    pair, llm, _ = await _pair(smoke, pair_settings, script[:4], session_manager, cost_tracker, prices)

    assert len(llm.requests) == 4  # the request after the block was never sent
    assert "no compaction block" in pair.invalid
    assert smoke.pair_verdict(pair).verdict == "INVALID"


@pytest.mark.parametrize(
    ("messages", "first"),
    [
        (
            [{"role": "assistant", "content": [{"type": "compaction", "content": "S"}, {"type": "text", "text": "x"}]}],
            True,
        ),
        ([{"role": "user", "content": [{"type": "text", "text": "hi"}]}], False),
        ([{"role": "user", "content": "hi"}], False),
        ([], False),
    ],
    ids=["block first", "user first", "plain string", "empty"],
)
def test_a_request_starts_with_the_block_only_when_its_first_content_block_is_one(smoke, messages, first):
    assert smoke._starts_with_block(messages) is first


def test_a_pair_whose_block_did_not_come_first_or_whose_addition_missed_a_tool_misses(smoke):
    pair = smoke.CompactionPair(
        block_first=False,
        surfaced_before=("t5", "t6", WEATHER),
        additions_after=(("t5",),),  # one addition, but it names one of the three tools surfaced before
        accepted=True,
    )

    checks = {c.name: c.passed for c in smoke.pair_verdict(pair).checks}

    assert checks["block first"] is False and checks["one addition"] is False
    assert checks["next request accepted"] is True


async def test_the_pair_says_what_the_request_after_the_block_started_with(
    smoke, pair_settings, session_manager, cost_tracker, prices, monkeypatch
):
    monkeypatch.setattr(smoke, "_starts_with_block", lambda messages: False)

    pair, _, _ = await _pair(smoke, pair_settings, _pair_script(), session_manager, cost_tracker, prices)

    assert pair.accepted is True  # precondition: the request went through
    assert pair.block_first is False  # what the check said, not a constant


async def test_a_pair_whose_compaction_never_falls_due_is_invalid_and_stops_after_turn_two(
    smoke, pair_settings, session_manager, cost_tracker, prices
):
    pair, llm, _ = await _pair(
        smoke, pair_settings, _pair_script()[:3], session_manager, cost_tracker, prices, at_tokens=10**9
    )

    assert len(llm.requests) == 3  # turn 1, turn 2 and its tool result: nothing else was sent
    assert "no compaction request was made" in pair.invalid
    assert smoke.pair_verdict(pair).verdict == "INVALID"


# ── 11b. The compaction pair on the command line ─────────────────────────────────────────────────────────────


def test_the_pair_dry_run_lists_its_five_requests_at_the_pair_ceilings_and_sends_nothing(smoke, capsys, pair_settings):
    code = smoke.main(["--compaction-pair", "--dry-run"], settings=pair_settings)

    lines = [line for line in capsys.readouterr().out.splitlines() if "check=compaction-pair" in line]
    assert code == 0
    assert [line.split(" check=")[1].split(" ")[0] for line in lines] == [
        f"compaction-pair/{label}" for label in ("turn-1", "turn-2", "turn-2-tool-result", "compaction", "turn-3")
    ]
    assert all("max_tokens=6000" in line and "effort=high" in line for line in lines)


def test_the_pair_dry_run_states_its_stops(smoke, capsys, pair_settings):
    smoke.main(["--compaction-pair", "--dry-run"], settings=pair_settings)

    assert "live stop at 8 requests or $0.25; nothing was sent" in capsys.readouterr().out


def test_a_live_pair_prints_every_step_saves_the_block_and_exits_with_the_verdict(
    smoke, capsys, monkeypatch, tmp_path, pair_settings, session_manager, cost_tracker, prices
):
    builder = _cli(smoke, monkeypatch, prices, pair_settings, _pair_script(), session_manager, cost_tracker)

    code = smoke.main(
        ["--compaction-pair", "--out-dir", str(tmp_path / "out")], settings=pair_settings, build_core=builder
    )

    printed = capsys.readouterr().out
    assert code == 0, printed
    assert builder.asked[0][1] == {"keep_compactor": True}  # the compactor stays on for this run
    assert os.environ["PINCER_MAX_TOKENS"] == "6000"  # a reply cannot cost more than 6000 x the output price
    for label in ("turn-1", "turn-2", "turn-2-tool-result", "compaction", "turn-3"):
        assert f"step {label}: " in printed
    assert "compaction pair: MET" in printed and "  PASS  next request accepted: " in printed
    assert "the block carries no tool_changes" in printed
    (path,) = (tmp_path / "out").glob("pair-*.json")
    document = json.loads(path.read_text())
    assert document["verdict"] == "MET" and document["accepted"] is True and document["tool_changes"] is None
    assert [s["label"] for s in document["steps"]][-2:] == ["compaction", "turn-3"]
    assert "SUMMARY" not in path.read_text()  # the summary's text is never saved, only its length
    assert document["summary_chars"] == len("SUMMARY")


def test_a_live_pair_whose_next_request_is_refused_prints_the_wording_and_exits_three(
    smoke, capsys, monkeypatch, tmp_path, pair_settings, session_manager, cost_tracker, prices
):
    wording = "tool_addition for 't5' duplicates the compaction block's tool_changes"
    script = _pair_script(third=Reject(400, wording))
    builder = _cli(smoke, monkeypatch, prices, pair_settings, script, session_manager, cost_tracker)

    code = smoke.main(
        ["--compaction-pair", "--out-dir", str(tmp_path / "out")], settings=pair_settings, build_core=builder
    )

    printed = capsys.readouterr().out
    assert code == 3
    assert f"step turn-3: REJECTED HTTP 400: {wording}" in printed
    assert "compaction pair: MISSED" in printed


def test_a_pair_on_settings_that_cannot_show_it_is_refused_before_a_core_is_built(
    smoke, capsys, monkeypatch, tmp_path, pair_settings, session_manager, cost_tracker, prices
):
    settings = pair_settings.model_copy(update={"reasoning_effort": "medium"})
    builder = _cli(smoke, monkeypatch, prices, settings, [], session_manager, cost_tracker)

    code = smoke.main(["--compaction-pair", "--out-dir", str(tmp_path / "out")], settings=settings, build_core=builder)

    assert code == 1
    assert "FAIL  pair settings: reasoning_effort is 'medium'" in capsys.readouterr().out
    assert builder.asked == []


def test_the_pair_is_a_measurement_of_its_own(smoke, capsys):
    with pytest.raises(SystemExit):
        smoke.main(["--compaction-pair", "--cost-baseline", "--dry-run"], settings=object())

    assert "are measurements of their own" in capsys.readouterr().err


def test_a_pair_stops_before_the_request_that_would_pass_its_spend_cap(
    smoke, capsys, monkeypatch, tmp_path, pair_settings, session_manager, cost_tracker, prices
):
    monkeypatch.setattr(smoke, "PAIR_MAX_COST_USD", 0.01)  # request 1 alone costs $0.0185
    builder = _cli(smoke, monkeypatch, prices, pair_settings, _pair_script(), session_manager, cost_tracker)

    code = smoke.main(
        ["--compaction-pair", "--out-dir", str(tmp_path / "out")], settings=pair_settings, build_core=builder
    )

    printed = capsys.readouterr().out
    assert code == 1
    assert "REFUSED: spend cap of $0.01 reached" in printed
    assert len(builder.llm.requests) == 1  # type: ignore[union-attr]


# ── 12. The default smoke run meters what it spends ──────────────────────────────────────────────────────────

_METERED = ([text("pong")], "end_turn", _usage(out=100, uncached=1000))  # haiku-5-5: 1,000 input + 100 output tokens


def _metered(smoke, capsys, monkeypatch, prices, argv, scripts, **kw):
    monkeypatch.setattr(smoke, "load_price_table", lambda: kw.pop("table", prices))
    build = FakeBuild(scripts)
    code = smoke.main(["--voice-model", _VOICE, *argv], settings=_smoke_settings(), build=build)
    return code, capsys.readouterr().out


def test_a_live_smoke_run_says_what_its_anthropic_requests_cost(smoke, capsys, monkeypatch, prices):
    code, out = _metered(smoke, capsys, monkeypatch, prices, ["--check", "effort-low"], {_VOICE: [_METERED]})

    expected = prices.cost("anthropic", "claude-haiku-5-5", smoke.TokenUsage(1000, 0, 0, 0, 100))
    assert code == 0 and expected > 0  # preconditions
    assert f"spent ${expected:.6f} on 1 Anthropic request(s) (cap $0.25); OpenAI-wire requests are not metered" in out


def test_a_smoke_run_stops_before_the_request_that_would_pass_its_spend_cap(smoke, capsys, monkeypatch, prices):
    monkeypatch.setattr(smoke, "SMOKE_MAX_COST_USD", 0.0000001)  # the first request passes it

    code, out = _metered(
        smoke, capsys, monkeypatch, prices, ["--check", "effort-low", "--check", "thinking-disabled"],
        {_VOICE: [_METERED, _METERED]},
    )  # fmt: skip

    assert code == 1
    assert "PASS  effort-low" in out
    assert "FAIL  thinking-disabled: spend cap of $0.00 reached" in out


def test_a_model_without_a_price_is_counted_not_fatal(smoke, capsys, monkeypatch, prices):
    code, out = _metered(
        smoke, capsys, monkeypatch, prices, ["--check", "effort-low"], {_VOICE: [_METERED]}, table=smoke.PriceTable()
    )

    assert code == 0  # the check itself passed
    assert "spent $0.000000 on 1 Anthropic request(s)" in out and "1 request(s) have no price" in out


def test_a_smoke_run_with_no_price_table_still_runs_and_says_it_is_unmetered(smoke, capsys, monkeypatch, prices):
    def broken() -> Any:
        raise smoke.PricingError(["no pincer.toml here"])

    monkeypatch.setattr(smoke, "load_price_table", broken)
    build = FakeBuild({_VOICE: [_METERED]})

    code = smoke.main(["--voice-model", _VOICE, "--check", "effort-low"], settings=_smoke_settings(), build=build)

    assert code == 0
    assert "unmetered: the price table could not be loaded" in capsys.readouterr().out


# ── 13. OpenAI's prompt cache and the order of a request body's keys ────────────────────────────────────────

AZURE = "azure-openai"
MINI = "gpt-5.4-mini"


class CachingOpenAI:
    """An OpenAI-compatible endpoint that reports `cached_tokens` from a script and records each body's key order."""

    def __init__(self, settings, cached: list[int | Exception]) -> None:
        self.cached = list(cached)
        self.bodies: list[dict[str, Any]] = []
        self.provider = OpenAICompatibleProvider(
            settings.model_copy(update={"openai_compatible_provider": AZURE, "openai_compatible_model": MINI}), AZURE
        )
        serve_openai(self.provider, self._handle)

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        self.bodies.append(json.loads(request.content))  # json.loads keeps the order of the keys on the wire
        step = self.cached.pop(0)
        if isinstance(step, Exception):
            raise step
        reply = {
            "id": "c",
            "object": "chat.completion",
            "created": 0,
            "model": MINI,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "pong"}}],
            "usage": {
                "prompt_tokens": 1500,
                "completion_tokens": 1,
                "total_tokens": 1501,
                "prompt_tokens_details": {"cached_tokens": step},
            },
        }
        return httpx2.Response(200, json=reply)


async def _cache_check(smoke, settings, cached, monkeypatch):
    monkeypatch.setattr(smoke, "OPENAI_CACHE_WAIT_S", 0.0)
    fake = CachingOpenAI(settings, cached)
    outcome = await smoke.check_openai_cache_key_order(fake.provider, MINI)
    return outcome, fake


async def test_the_cache_check_sends_one_prompt_in_two_key_orders_and_reads_cached_tokens(
    smoke, deferred_settings, monkeypatch
):
    outcome, fake = await _cache_check(smoke, deferred_settings, [0, 1024, 1024], monkeypatch)

    assert len(fake.bodies) == 3  # precondition
    orders = [list(body) for body in fake.bodies]
    assert orders[0] == orders[1] and orders[0][0] == "model"  # the 3.x order, twice
    assert orders[2][0] == "messages" and sorted(orders[2]) == sorted(orders[0])  # the same keys, another order
    assert len({json.dumps(body, sort_keys=True) for body in fake.bodies}) == 1  # one content, three orders
    assert outcome.status == "PASS"
    assert "cached 0, then 1024 on an identical repeat, then 1024 reordered" in outcome.detail


async def test_a_cache_that_misses_the_identical_repeat_leaves_the_order_unjudged(
    smoke, deferred_settings, monkeypatch
):
    outcome, fake = await _cache_check(smoke, deferred_settings, [0, 0, 0, 0], monkeypatch)

    assert outcome.status == "SKIP" and "identical repeat" in outcome.detail  # the control failed: no verdict
    assert len(fake.bodies) == 3  # the repeat was tried once more after a pause, and the reorder was not sent


async def test_a_cache_that_hits_a_repeat_but_not_a_reordered_body_fails_the_check(
    smoke, deferred_settings, monkeypatch
):
    outcome, _ = await _cache_check(smoke, deferred_settings, [0, 1024, 0], monkeypatch)

    assert outcome.status == "FAIL" and "key order" in outcome.detail


async def test_a_repeat_that_hits_only_after_a_pause_is_still_a_control(smoke, deferred_settings, monkeypatch):
    outcome, fake = await _cache_check(smoke, deferred_settings, [0, 0, 1024, 1024], monkeypatch)

    assert outcome.status == "PASS" and len(fake.bodies) == 4


def test_the_cache_check_is_planned_as_three_requests_and_named(smoke, capsys, deferred_settings):
    settings = deferred_settings.model_copy(
        update={
            "openai_compatible_provider": AZURE,
            "openai_compatible_model": MINI,
            "openai_compatible_base_url": "https://example.invalid/v1",
            "openai_compatible_api_key": SecretStr("sk-test-placeholder"),
        }
    )

    code = smoke.main(
        ["--dry-run", "--check", "openai-cache-key-order", "--openai-model", f"{AZURE}:{MINI}"], settings=settings
    )

    lines = [line for line in capsys.readouterr().out.splitlines() if "check=openai-cache-key-order" in line]
    assert code == 0 and len(lines) == 3


# ── 14. The rejection probe: Anthropic's own wording of what it refuses, and what Pincer would learn from it ──

_ACCEPTED = ([text("hi")], "end_turn", _usage(uncached=700, out=2))
_WORDINGS = {
    "defer-no-beta": "tools.1.defer_loading: Extra inputs are not permitted",
    "addition-no-beta": "messages.1.role: Input should be 'user' or 'assistant'",
    "unknown-beta": "Unexpected value(s) `inline-tools-2099-01-01` for the `anthropic-beta` header.",
    "other-model": "messages.1: mid-conversation system messages are not supported by this model",
    "undeclared": "messages.1.content.0: tool_addition/tool_removal references unknown tool 'probe_never_declared'",
}


def _probe_script(accepted_control=True):
    return [
        _ACCEPTED if accepted_control else Reject(400, "control refused"),
        *[Reject(400, text_) for text_ in _WORDINGS.values()],
    ]


async def _rejections(smoke, settings, scripted, prices, *, gate=None):
    async with ScriptedAnthropic(settings, scripted) as llm:
        gate = gate or smoke.RequestGate(10, 1.0)
        probe = await smoke.run_rejection_probe(
            llm.provider, settings, gate=gate, prices=prices, emit=lambda _line: None
        )
    return probe, llm, gate


async def test_the_probe_records_each_refusal_verbatim_and_what_pincer_would_learn_from_it(
    smoke, deferred_settings, prices
):
    probe, llm, _ = await _rejections(smoke, deferred_settings, _probe_script(), prices)

    assert [r.label for r in probe.results] == ["control", *_WORDINGS]  # precondition: all six were sent
    by_label = {r.label: r for r in probe.results}
    assert by_label["control"].status == 200
    for label, wording in _WORDINGS.items():
        assert by_label[label].status == 400 and by_label[label].message == f"HTTP 400: {wording}"
    # what Pincer's own matcher would switch off: the field refusal and the role refusal name the feature (the role
    # one is what an endpoint without the beta answers to a tool addition); the others it ignores
    learning = ("defer-no-beta", "addition-no-beta")
    assert [by_label[label].learned for label in learning] == [("tool-changes",)] * len(learning)
    assert all(by_label[label].learned == () for label in _WORDINGS if label not in learning)
    # the request shapes: the control and the refusals that ask about the beta carry it, the two "no beta" ones do not
    headers = [h.get("anthropic-beta", "") for h in llm.headers]
    assert [BETA in h for h in headers] == [True, False, False, False, True, True]
    assert "inline-tools-2099-01-01" in headers[3]
    assert [r["model"] for r in llm.requests] == [SONNET, SONNET, SONNET, SONNET, "claude-sonnet-5", SONNET]
    assert all(r["max_tokens"] == 1 for r in llm.requests)
    assert probe.verdict == "DONE"
    assert probe.unknown_beta_format is True  # Pincer's matcher reads the unknown-beta text the API gave


async def test_a_control_the_api_refuses_voids_the_probe_and_nothing_else_is_sent(smoke, deferred_settings, prices):
    probe, llm, _ = await _rejections(smoke, deferred_settings, _probe_script(accepted_control=False), prices)

    assert len(llm.requests) == 1
    assert probe.verdict == "INVALID" and "control" in probe.invalid


async def test_a_request_the_api_accepts_instead_of_refusing_is_reported_and_priced(smoke, deferred_settings, prices):
    script = _probe_script()
    script[1] = _ACCEPTED  # defer_loading with no beta is taken

    probe, _, gate = await _rejections(smoke, deferred_settings, script, prices)

    taken = next(r for r in probe.results if r.label == "defer-no-beta")
    assert taken.status == 200 and taken.message == "accepted"
    assert gate.spent == pytest.approx(2 * prices.cost("anthropic", SONNET, smoke.TokenUsage(700, 0, 0, 0, 2)))


async def test_the_probe_stops_at_its_spend_cap(smoke, deferred_settings, prices):
    gate = smoke.RequestGate(10, 0.000001)  # the control costs more than this

    probe, llm, _ = await _rejections(smoke, deferred_settings, _probe_script(), prices, gate=gate)

    assert len(llm.requests) == 1 and "spend cap" in probe.refused
    assert probe.verdict == "INCOMPLETE"


def test_the_probe_is_planned_as_six_requests_at_one_token(smoke, capsys, deferred_settings):
    code = smoke.main(["--rejection-probe", "--dry-run"], settings=deferred_settings)

    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if "check=rejection-probe" in line]
    assert code == 0 and len(lines) == 6
    assert all("max_tokens=1 " in line for line in lines)
    assert "live stop at 9 requests or $0.03; nothing was sent" in out


# ── 15. The layout of each request: roles, block types, cache markers, no text ──────────────────────────────


async def test_each_request_records_its_layout_without_any_text(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    baseline, llm = await _run(smoke, deferred_settings, _CONVERSATION, session_manager, cost_tracker, prices)

    first, second = baseline.requests[0].layout, baseline.requests[1].layout
    added = baseline.requests[0].additions
    assert added > 0 and len(baseline.requests) == 6  # preconditions
    # request 1: a user message (its text blocks) and one system message of tool_addition blocks, nothing else
    assert [m["role"] for m in first["messages"]] == ["user", "system"]
    assert first["messages"][1]["blocks"] == [["tool_addition", added]]  # run-length: one block type, N blocks
    # request 2: that prefix, then the reply and the next user turn (this turn ranks no new tool: no addition)
    assert [m["role"] for m in second["messages"]] == ["user", "system", "assistant", "user"]
    assert second["messages"][:2] == first["messages"]
    # the cache markers: the top-level automatic one, the 1h one on the last non-deferred tool and on the system block
    assert first["cache_control"] == {"type": "ephemeral"}
    assert first["tools"]["marked"] == [{"index": NAMES.index(MEMORY_TOOL), "name": MEMORY_TOOL, "deferred": False,
                                         "cache_control": {"type": "ephemeral", "ttl": "1h"}}]  # fmt: skip
    assert first["tools"]["declared"] == len(NAMES) and first["tools"]["deferred"] == len(NAMES) - 2
    assert first["system"] == [{"blocks": 1, "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
    # no message block carries a marker (the API places the automatic one), and no text is recorded
    assert not [kind for m in first["messages"] for kind, _ in m["blocks"] if "cache_control" in kind]
    sent_text = [b["text"] for m in llm.requests[0]["messages"] if m["role"] == "user" for b in m["content"]]
    assert sent_text and not any(t in json.dumps(first) for t in sent_text)


def test_the_layout_is_saved_in_the_json_and_the_text_stays_out_of_it(
    smoke, capsys, monkeypatch, tmp_path, deferred_settings, session_manager, cost_tracker, prices, reference
):
    builder = _cli(smoke, monkeypatch, prices, deferred_settings, _CONVERSATION, session_manager, cost_tracker)
    code = smoke.main(
        ["--cost-baseline", "--compare", str(reference), "--out-dir", str(tmp_path / "out")],
        settings=deferred_settings,
        build_core=builder,
    )

    (path,) = (tmp_path / "out").glob("baseline-*.json")
    document = json.loads(path.read_text())
    layouts = [r["layout"] for r in document["requests"]]
    assert code in (0, 3, 4) and len(layouts) == 6  # preconditions
    assert [len(layout["messages"]) for layout in layouts][:3] == [2, 4, 7]  # turn 2 added nothing, turn 3 did
    assert "Opera" not in path.read_text() and "The old town" not in path.read_text()  # the replies' text


def test_the_layout_names_a_marker_wherever_it_is_found_and_never_the_text(smoke):
    kwargs = {
        "cache_control": {"type": "ephemeral"},
        "tools": [
            {"name": "core", "description": "SECRET-TEXT"},
            {"name": "late", "description": "x", "defer_loading": True, "cache_control": {"type": "ephemeral"}},
        ],
        "system": [{"type": "text", "text": "SECRET-SYSTEM", "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "SECRET-USER"}, {"type": "text", "text": "y"}]},
            {"role": "user", "content": "a plain string"},
            {"role": "assistant", "content": [{"type": "text", "text": "z", "cache_control": {"type": "ephemeral"}}]},
        ],
    }

    layout = smoke._layout(kwargs)

    assert layout["tools"]["marked"] == [
        {"index": 1, "name": "late", "deferred": True, "cache_control": {"type": "ephemeral"}}
    ]
    assert layout["messages"] == [
        {"role": "user", "blocks": [["text", 2]], "chars": [11, 1]},  # lengths only: "SECRET-USER" is 11
        {"role": "user", "blocks": [["text", 1]], "chars": [14]},
        {"role": "assistant", "blocks": [["text:cache_control", 1]], "chars": [1]},
    ]
    assert layout["system"] == [{"blocks": 1, "cache_control": {"type": "ephemeral", "ttl": "1h"}}]
    assert "SECRET" not in json.dumps(layout)


# ── 16. The cache-read probe: three chains, is an addition read back when a reply follows it? ──────────────


def _cp_reply(w1, w5, read, *, thinks=False):
    blocks = [thinking("weighing", "SIG-p"), text("ok")] if thinks else [text("ok")]
    return (blocks, "end_turn", _usage(w1=w1, w5=w5, read=read, out=5, uncached=2))


def _cp_script(*, c1_read=9484, c2_read=12900, c3_read=12900, cold_read=0, c1_b=None):
    """Six replies. C1-A writes the shared prefix (9,700 at 1h) and its own tail (3,200 at 5m): a prompt of 12,902.
    C2-A and C3-A read the prefix and write their tails. Each B reads `*_read` tokens of its A's 12,902."""
    return [
        _cp_reply(9700, 3200, cold_read, thinks=True),
        c1_b or _cp_reply(0, 3400, c1_read, thinks=True),
        _cp_reply(0, 3200, 9700),
        _cp_reply(0, 1500, c2_read),
        _cp_reply(0, 3200, 9700, thinks=True),
        _cp_reply(0, 400, c3_read),
    ]


NONCES = ("pppp0000", "cccc1111", "dddd2222", "eeee3333")


C123 = ["c1", "c2", "c3"]  # probe 2's chains: R1's parameters, plain, no binding (two-block user message)


async def _cache_probe(smoke, settings, scripted, prices, *, gate=None, chains=None, prefix="full"):
    async with ScriptedAnthropic(settings, scripted) as llm:
        _serve_counts(llm)
        gate = gate or smoke.RequestGate(20, 5.0)
        probe = await smoke.run_cache_probe(
            llm.provider, settings, gate=gate, prices=prices, nonces=NONCES, emit=lambda _line: None,
            chains=smoke.cache_probe_chains(chains) if chains else (), prefix=prefix,
        )  # fmt: skip
    return probe, llm, gate


def _serve_counts(llm, tokens=12_900):
    """The scripted API's token counter (free in the real one): `Transport` serves `/count_tokens` itself, with the
    same count for every prompt (the size of the probe's A)."""
    counting = Transport(llm)
    counting.fixed = tokens
    serve_anthropic(llm.provider, counting)
    llm.counts = counting.bodies


def _added(request):
    return [b["tool"]["name"] for m in request["messages"] if m["role"] == "system" for b in m["content"]]


async def test_the_chains_send_r1s_shape_with_two_text_blocks_and_differ_only_in_the_request_parameters(
    smoke, deferred_settings, prices
):
    probe, llm, _ = await _cache_probe(smoke, deferred_settings, _cp_script(), prices, chains=C123)

    assert len(llm.requests) == 6  # precondition: the three chains ran
    a1, b1, a2, b2, a3, b3 = llm.requests
    for request in (b1, b2, b3):  # B is R1's shape in every chain: the reply, a new turn, a new addition last
        assert [m["role"] for m in request["messages"]] == ["user", "system", "assistant", "user", "system"]
    for request in (a1, a2, a3):
        assert [m["role"] for m in request["messages"]] == ["user", "system"]
    assert len(_added(a1)) == 15 and _added(b1)[:15] == _added(a1) and len(_added(b1)) == 22
    # a user message is a context block (379 characters) and the text, as in R1; the context is the same every turn
    first, second = b1["messages"][0]["content"], b1["messages"][3]["content"]
    assert [b["type"] for b in first] == ["text", "text"] and len(first[0]["text"]) == 379
    assert first[0] == second[0]
    # tools and system are one shared prefix in all six; each chain has its own text in the first user message
    assert len({json.dumps(r["tools"]) for r in llm.requests}) == 1
    assert len({json.dumps(r["system"]) for r in llm.requests}) == 1
    assert [t["name"] for t in a1["tools"] if NONCES[0] in t["description"]] == ["probe_core_00"]
    for request, nonce in ((a1, NONCES[1]), (b1, NONCES[1]), (a2, NONCES[2]), (b2, NONCES[2]), (a3, NONCES[3])):
        assert nonce in request["messages"][0]["content"][-1]["text"]
    assert all(r["max_tokens"] == 600 for r in llm.requests)
    # the parameters: C1 = R1's, C2 = none of thinking, effort, binding and its beta, C3 = no binding
    binding = {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    betas = lambda i: set(llm.headers[i].get("anthropic-beta", "").split(","))  # noqa: E731
    for i in (0, 1):
        assert (llm.requests[i]["thinking"], llm.requests[i]["output_config"]) == (binding, {"effort": "medium"})
        assert betas(i) == {"thinking-binding-controls-2026-08-01", BETA}
    for i in (2, 3):
        assert "thinking" not in llm.requests[i] and "output_config" not in llm.requests[i]
        assert betas(i) == {BETA}
    for i in (4, 5):
        assert (llm.requests[i]["thinking"], llm.requests[i]["output_config"]) == (
            {"type": "adaptive"},
            {"effort": "medium"},
        )
        assert betas(i) == {BETA}
    assert [c.name for c in probe.chains] == ["c1", "c2", "c3"] and probe.verdict == "DONE"


async def test_the_replies_are_replayed_with_their_thinking_blocks_as_pincer_stores_them(
    smoke, deferred_settings, prices
):
    _, llm, _ = await _cache_probe(smoke, deferred_settings, _cp_script(), prices, chains=C123)

    reply = llm.requests[1]["messages"][2]  # C1-B's assistant message: C1-A's reply
    assert [b["type"] for b in reply["content"]] == ["thinking", "text"]  # not dropped
    assert reply["content"][0]["signature"] == "SIG-p"


async def test_the_probe_says_per_chain_how_much_b_read_back_wrote_and_thought(smoke, deferred_settings, prices):
    # C1-B read 9,484 of A's 12,902 (the R1 miss); C2-B and C3-B read 12,900
    probe, _, _ = await _cache_probe(smoke, deferred_settings, _cp_script(), prices, chains=C123)

    chains = {c.name: c for c in probe.chains}
    assert [(c.a.usage.prompt_tokens, c.unread) for c in chains.values()] == [(12902, 3418), (12902, 2), (12902, 2)]
    assert [c.read_through_addition for c in chains.values()] == [False, True, True]
    assert [c.a.thinking_blocks for c in chains.values()] == [1, 0, 1]
    notes = "\n".join(smoke.cache_probe_notes(probe))
    assert (
        "chain c1 (R1's request parameters): B read 9484 of A's 12902 tokens (unread 3418), wrote 3400 at 5m and 0 at "
        "1h, uncached 2, thinking blocks A 1 / B 1, dropped by the API 0: did NOT read through A's addition" in notes
    )
    assert "chain c2 (no thinking, effort, binding or binding beta): B read 12900 of A's 12902" in notes
    assert "thinking blocks A 0 / B 0" in notes and "read through A's addition" in notes


async def test_a_first_request_that_is_not_cold_stops_the_probe_at_once(smoke, deferred_settings, prices):
    probe, llm, _ = await _cache_probe(smoke, deferred_settings, _cp_script(cold_read=500), prices)

    assert len(llm.requests) == 1 and probe.verdict == "INVALID" and "not a cold start" in probe.invalid


async def test_the_gate_refuses_a_request_whose_worst_case_would_pass_the_cap_before_it_is_sent(
    smoke, deferred_settings, prices
):
    # each prompt counts 12,900 tokens: a worst case of $0.0576 (all written at 1h, 600 reply tokens). A is admitted
    # (0.0576 <= 0.10) and costs $0.0469; B's worst case would take the spend to $0.1045
    probe, llm, gate = await _cache_probe(
        smoke, deferred_settings, _cp_script(), prices, gate=smoke.RequestGate(20, 0.10)
    )

    assert len(llm.requests) == 1 and probe.verdict == "INCOMPLETE"  # B was never sent
    assert "worst case $0.0576 would pass the spend cap of $0.10 ($0.0469 spent)" in probe.refused
    assert gate.spent < 0.05


async def test_a_request_that_does_not_fit_even_alone_is_refused_before_anything_is_sent(
    smoke, deferred_settings, prices
):
    probe, llm, _ = await _cache_probe(smoke, deferred_settings, _cp_script(), prices, gate=smoke.RequestGate(20, 0.05))

    assert llm.requests == [] and "would pass the spend cap" in probe.refused


async def test_a_request_over_the_breakpoint_limit_is_refused_before_anything_is_sent(
    smoke, deferred_settings, prices, monkeypatch
):
    monkeypatch.setattr(smoke, "CACHEPROBE_MAX_BREAKPOINTS", 2)  # every request carries three

    async with ScriptedAnthropic(deferred_settings, _cp_script()) as llm:
        with pytest.raises(smoke.BaselineRefused, match="3 cache breakpoints"):
            await smoke.run_cache_probe(
                llm.provider, deferred_settings, gate=smoke.RequestGate(20, 5.0), prices=prices, nonces=NONCES,
                emit=lambda _line: None,
            )  # fmt: skip

    assert llm.requests == []  # nothing was sent: the whole probe is checked first


async def test_a_b_the_api_refuses_is_reported_verbatim_and_the_other_chains_go_on(smoke, deferred_settings, prices):
    wording = "thinking.block_binding: mismatch"
    script = _cp_script(c1_b=Reject(400, wording))

    probe, llm, _ = await _cache_probe(smoke, deferred_settings, script, prices, chains=C123)

    assert len(llm.requests) == 6 and probe.verdict == "DONE"  # precondition: every request was sent
    c1 = probe.chains[0]
    assert c1.b is None and c1.error == f"HTTP 400: {wording}"
    assert f"chain c1 (R1's request parameters): B was REJECTED: HTTP 400: {wording}" in "\n".join(
        smoke.cache_probe_notes(probe)
    )


def _provider_builder(settings, scripted):
    class Build:
        def __call__(self, settings_, name, model):
            self.llm = ScriptedAnthropic(settings, scripted)
            _serve_counts(self.llm)
            return self.llm.provider

    return Build()


def test_the_dry_run_prints_every_request_with_its_layout_and_parameters_and_no_text(
    smoke, capsys, monkeypatch, deferred_settings, prices
):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    build = _provider_builder(deferred_settings, [])

    code = smoke.main(["--cache-probe", "--dry-run", "--count-prompts"], settings=deferred_settings, build=build)

    out = capsys.readouterr().out
    plan = [line for line in out.splitlines() if "check=cache-probe" in line]
    layouts = [line for line in out.splitlines() if line.startswith("chain ") and ": messages:" in line]
    params = [line for line in out.splitlines() if line.startswith("chain ") and ": params:" in line]
    assert code == 0 and len(plan) == 12 and len(layouts) == 6 and len(params) == 6 and build.llm.requests == []
    # each paid request is planned behind the free count of its prompt (6 paid requests and 6 counts)
    assert [line.split(" check=")[1].split(" ")[0] for line in plan] == [
        f"cache-probe/{kind}p{n}-{x}" for n in (1, 2, 3) for x in "AB" for kind in ("precount-", "")
    ]
    # each of the six prompts counts 12,900 tokens; the worst case of one is 12,900 x $4 + 600 x $10 = $0.0576
    assert "chain p1 request A: 12900 prompt tokens, worst case $0.0576" in out
    assert "the sum of the worst cases is $0.3456 " in out and "cache ttl 1h, full prefix" in out
    assert "the gate refuses a request whose own worst case plus the spend so far passes $0.14" in out
    assert "12 requests (6 free token counts; bound: 40 requests)" in out
    assert "live stop at 15 requests; only free token counts were sent, no billed request" in out
    assert (
        "chain p1 request A: messages: user[text:2], system[tool_addition:15]; tools: 50 declared, 30 deferred"
        in layouts[0]
    )
    # P1: B carries the marker on the 15th block of the first addition (a run of its own)
    assert (
        "system[tool_addition:14 tool_addition:cache_control:1], assistant[text:1], user[text:2], "
        "system[tool_addition:7]" in layouts[1]
    )
    # P2: one merged block per user message; P3: the same two blocks (their order is not in a layout)
    assert (
        "user[text:1], system[tool_addition:15], assistant[text:1], user[text:1], system[tool_addition:7]" in layouts[3]
    )
    assert (
        "user[text:2], system[tool_addition:15], assistant[text:1], user[text:2], system[tool_addition:7]" in layouts[5]
    )
    # the block sizes show the order without any text: context 379 characters first (P1), merged (P2), last (P3)
    assert "user text sizes: 0:379+54" in layouts[0] and "user text sizes: 0:435, 3:415" in layouts[3]
    assert "user text sizes: 0:54+379, 3:34+379" in layouts[5]
    assert all("thinking=- effort=- betas=['inline-tools-2026-09-15']" in line for line in params)
    for text_ in ("Say hi", "Say bye", "Reference table", "Looks up one kind", "Current date"):
        assert text_ not in out


def test_the_chains_to_run_can_be_chosen_and_an_unknown_one_is_refused(
    smoke, capsys, monkeypatch, deferred_settings, prices
):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    build = _provider_builder(deferred_settings, [])
    code = smoke.main(
        ["--cache-probe", "--cache-chains", "p4", "--dry-run", "--count-prompts"],
        settings=deferred_settings,
        build=build,
    )
    out = capsys.readouterr().out
    assert code == 0 and "chain p4 request A:" in out and "chain p1 request A:" not in out
    assert "the sum of the worst cases is $0.1152 " in out and "live stop at 7 requests" in out

    for argv, message in [
        (["--cache-probe", "--cache-chains", "p1,zz", "--dry-run"], "unknown chain(s) zz"),
        (["--cache-chains", "p1", "--dry-run"], "--cache-chains goes with --cache-probe"),
    ]:
        with pytest.raises(SystemExit):
            smoke.main(argv, settings=deferred_settings, build=build)
        assert message in capsys.readouterr().err


async def test_the_candidate_chains_differ_from_the_plain_one_only_where_they_should(smoke, deferred_settings, prices):
    script = [_cp_reply(9700, 3200, 0), _cp_reply(0, 3400, 9900)] + [
        _cp_reply(0, 3200, 9700),
        _cp_reply(0, 3400, 9900),
    ] * 2
    _, llm, _ = await _cache_probe(smoke, deferred_settings, script, prices)  # p1, p2, p3
    p1a, p1b, p2a, p2b, p3a, p3b = llm.requests

    def blocks(request, i):
        return (
            [b["text"][:12] for b in request["messages"][i]["content"]]
            if isinstance(request["messages"][i]["content"], list)
            else None
        )

    def breakpoints(request):
        return smoke._breakpoints(request)

    # P1: the marker is on B only, on the last block of the first addition, and makes four breakpoints
    assert [breakpoints(r) for r in (p1a, p1b)] == [3, 4]
    assert p1b["messages"][1]["content"][14]["cache_control"] == {"type": "ephemeral"}
    assert all("cache_control" not in b for b in p1b["messages"][1]["content"][:14])
    assert p1b["messages"][4]["content"][-1].get("cache_control") is None  # the second addition is not marked
    # P2: the context and the text are ONE block (context first), in both user messages
    for request, i in ((p2a, 0), (p2b, 0), (p2b, 3)):
        content = request["messages"][i]["content"]
        assert not isinstance(content, list) or len(content) == 1  # a string, or a list of one block
    merged = p2a["messages"][0]["content"]
    merged_text = merged if isinstance(merged, str) else merged[0]["text"]
    assert merged_text.startswith("[Current date and time]") and "[chain dddd2222]" in merged_text
    # P3: the context block comes after the text in both user messages
    for i in (0, 3):
        first, second = p3b["messages"][i]["content"]
        assert second["text"].startswith("[Current date and time]") and not first["text"].startswith("[Current")
    # P1 and P3 have no other marker; everything else is the plain chain's
    assert [breakpoints(r) for r in (p2a, p2b, p3a, p3b)] == [3, 3, 3, 3]
    assert all("thinking" not in r and "output_config" not in r for r in llm.requests)


async def test_chain_p4_marks_the_context_block_of_the_first_user_message_in_both_requests(
    smoke, deferred_settings, prices
):
    script = [_cp_reply(9700, 3200, 0), _cp_reply(0, 3400, 9900)]
    _, llm, _ = await _cache_probe(smoke, deferred_settings, script, prices, chains=["p4"])
    a, b = llm.requests

    for request in (a, b):
        first = request["messages"][0]["content"]
        assert first[0]["text"].startswith("[Current date and time]") and first[0]["cache_control"] == {
            "type": "ephemeral"
        }
        assert "cache_control" not in first[1]
        assert smoke._breakpoints(request) == 4
    assert "cache_control" not in b["messages"][3]["content"][0]  # the second user message is not marked


def test_a_live_probe_prints_the_chains_and_saves_every_layout(
    smoke, capsys, monkeypatch, tmp_path, deferred_settings, prices
):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    monkeypatch.setattr(smoke, "source_state", lambda repo: {"head": "abc1234", "base": "def5678"})
    script = [_cp_reply(9700, 3200, 0), _cp_reply(0, 3400, 12900)] + [
        _cp_reply(0, 3200, 9700),
        _cp_reply(0, 1500, 12900),
    ] * 2
    build = _provider_builder(deferred_settings, script)

    code = smoke.main(["--cache-probe", "--out-dir", str(tmp_path / "out")], settings=deferred_settings, build=build)

    printed = capsys.readouterr().out
    assert code == 0, printed
    assert (
        "chain p1 (marker on the last block of the first addition): B read 12900 of A's 12902 tokens (unread 2)"
        in printed
    )
    assert "chain p3 (context block last): B read 12900" in printed and "cache probe: DONE" in printed
    (path,) = (tmp_path / "out").glob("cache-probe-*.json")
    document = json.loads(path.read_text())
    assert [c["name"] for c in document["chains"]] == ["p1", "p2", "p3"]
    assert document["meta"]["chains"][0] == "p1:plain:two:addition"
    p1_b = document["chains"][0]["requests"][1]["layout"]
    assert p1_b["messages"][1]["blocks"] == [["tool_addition", 14], ["tool_addition:cache_control", 1]]
    p2_a = document["chains"][1]["requests"][0]["layout"]
    assert p2_a["messages"][0]["blocks"] == [["text", 1]]
    assert "Say hi" not in path.read_text() and "Current date" not in path.read_text()


async def test_chain_d_is_probe_1s_parameters_with_the_two_block_message_and_chain_e_the_reverse(
    smoke, deferred_settings, prices
):
    script = [_cp_reply(9700, 3200, 0), _cp_reply(0, 3400, 9900), _cp_reply(0, 3200, 9700), _cp_reply(0, 3400, 9900)]
    _, llm, _ = await _cache_probe(smoke, deferred_settings, script, prices, chains=["d", "e"])
    d_a, d_b, e_a, e_b = llm.requests

    for request in (d_a, d_b):  # D: thinking disabled with tools = between_tools, effort low, 100 tokens, two blocks
        assert request["thinking"] == {"type": "between_tools"} and request["output_config"] == {"effort": "low"}
        assert request["max_tokens"] == 100
        assert [b["type"] for b in request["messages"][0]["content"]] == ["text", "text"]
        assert request["messages"][0]["content"][0]["text"].startswith("[Current date and time]")
    for request in (e_a, e_b):  # E: nothing about thinking, 600 tokens, ONE short block with no context at all
        assert "thinking" not in request and "output_config" not in request and request["max_tokens"] == 600
        content = request["messages"][0]["content"]
        assert isinstance(content, str) or len(content) == 1  # one block
        text_ = content if isinstance(content, str) else content[0]["text"]
        assert text_.startswith("Say hi in one short sentence.") and "[Current date" not in text_
    assert "[Current date" not in json.dumps(e_b["messages"])  # not in the second turn either


def test_a_cache_probe_can_be_given_its_own_spend_cap(smoke, capsys, monkeypatch, deferred_settings, prices):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    build = _provider_builder(deferred_settings, [])

    smoke.main(
        ["--cache-probe", "--cache-chains", "d,e", "--max-cost", "0.11", "--dry-run"],
        settings=deferred_settings,
        build=build,
    )

    out = capsys.readouterr().out
    assert "passes $0.11; live stop at 11 requests; nothing was sent" in out
    assert "check=cache-probe/d-A max_tokens=100 effort=low thinking=disabled" in out


# ── 17. The gate admits a request only if its own worst case fits under the cap ─────────────────────────────


def test_a_request_is_admitted_only_if_the_spend_so_far_plus_its_worst_case_fits_under_the_cap(smoke):
    gate = smoke.RequestGate(10, 0.10)
    gate.add_cost(0.06)

    gate.check(0.04)  # exactly the cap: fine
    with pytest.raises(smoke.LiveLimitReached, match="worst case \\$0.0450 would pass the spend cap of \\$0.10"):
        gate.check(0.045)

    assert gate.sent == 0  # `check` counts nothing: `admit` does


def test_the_worst_case_of_a_request_is_every_prompt_token_written_at_the_dearest_rate_plus_every_reply_token(
    smoke, prices
):
    # sonnet-5-5 per MTok: input 2, 5m write 2.5, 1h write 4, output 10
    worst = smoke.worst_case_usd(prices, "claude-sonnet-5-5", prompt_tokens=10_000, max_tokens=600)

    assert worst == pytest.approx((10_000 * 4.0 + 600 * 10.0) / 1e6)  # the 1h write is the dearest


async def test_chains_f_g_h_change_one_request_parameter_each(smoke, deferred_settings, prices):
    script = [_cp_reply(9700, 3200, 0), _cp_reply(0, 3400, 9900)] * 3
    _, llm, _ = await _cache_probe(smoke, deferred_settings, script, prices, chains=["f", "g", "h"], prefix="small")
    f_a, f_b, g_a, g_b, h_a, h_b = llm.requests

    for request in (f_a, f_b):  # F: nothing about thinking or effort, 100 tokens
        assert "thinking" not in request and "output_config" not in request and request["max_tokens"] == 100
    for request in (g_a, g_b):  # G: thinking disabled (between_tools) only, 600 tokens
        assert request["thinking"] == {"type": "between_tools"} and "output_config" not in request
        assert request["max_tokens"] == 600
    for request in (h_a, h_b):  # H: effort low only, 600 tokens
        assert request["output_config"] == {"effort": "low"} and "thinking" not in request
        assert request["max_tokens"] == 600
    # all of them the same two-block user message and the plain betas
    assert all([b["type"] for b in r["messages"][0]["content"]] == ["text", "text"] for r in llm.requests)
    assert all(llm.headers[i].get("anthropic-beta") == BETA for i in range(6))


async def test_with_the_small_prefix_each_chain_writes_a_smaller_prefix_of_its_own(smoke, deferred_settings, prices):
    script = [_cp_reply(1500, 3200, 0), _cp_reply(0, 3400, 4700)] * 3
    probe, small, _ = await _cache_probe(
        smoke, deferred_settings, script, prices, chains=["f", "g", "h"], prefix="small"
    )
    _, full, _ = await _cache_probe(smoke, deferred_settings, _cp_script(), prices, chains=["f", "g", "h"])

    assert probe.verdict == "DONE"  # precondition: every A started cold on its own prefix
    a_requests = [small.requests[i] for i in (0, 2, 4)]
    # 4 core tools and a shorter system prompt than the full prefix's 20 and 2 x the table
    core = lambda r: [t["name"] for t in r["tools"] if t["name"].startswith("probe_core_")]  # noqa: E731
    assert len(core(a_requests[0])) == 4 and len(core(full.requests[0])) == 20
    assert len(a_requests[0]["system"][0]["text"]) < len(full.requests[0]["system"][0]["text"]) / 2
    # each chain's nonce is on its own first core tool: three different prefixes, nothing shared
    carriers = [
        [t["name"] for t in r["tools"] if n in t["description"]] for r, n in zip(a_requests, NONCES[1:], strict=True)
    ]
    assert carriers == [["probe_core_00"]] * 3
    assert len({json.dumps(r["tools"]) for r in a_requests}) == 3


async def test_with_the_small_prefix_a_chain_whose_first_request_reads_a_prefix_voids_the_probe(
    smoke, deferred_settings, prices
):
    script = [_cp_reply(1500, 3200, 0), _cp_reply(0, 3400, 4700), _cp_reply(0, 3200, 1500)]  # g's A read a prefix

    probe, llm, _ = await _cache_probe(smoke, deferred_settings, script, prices, chains=["f", "g"], prefix="small")

    assert (
        len(llm.requests) == 3
        and probe.verdict == "INVALID"
        and "chain g request A was not a cold start" in probe.invalid
    )


async def test_a_cold_start_is_a_first_request_that_wrote_and_read_nothing_at_the_5_minute_rate_too(
    smoke, deferred_settings, prices
):
    settings = deferred_settings.model_copy(update={"prompt_cache_ttl": "5m"})
    script = [_cp_reply(0, 12_900, 0), _cp_reply(0, 3400, 9900)]

    probe, llm, _ = await _cache_probe(smoke, settings, script, prices, chains=["f"], prefix="small")

    assert probe.verdict == "DONE"  # no 1h write anywhere: the old check called this INVALID
    marked = [t for t in llm.requests[0]["tools"] if "cache_control" in t]
    assert marked[0]["cache_control"] == {"type": "ephemeral"} and llm.requests[0]["system"][0]["cache_control"] == {
        "type": "ephemeral"
    }


def test_with_a_5_minute_cache_the_worst_case_writes_at_the_5_minute_rate(smoke, prices):
    # sonnet-5-5 per MTok: 5m write 2.5, 1h write 4, output 10
    at_5m = smoke.worst_case_usd(prices, "claude-sonnet-5-5", prompt_tokens=10_000, max_tokens=600, ttl="5m")

    assert at_5m == pytest.approx((10_000 * 2.5 + 600 * 10.0) / 1e6)


async def test_the_gate_uses_the_5_minute_write_rate_when_the_cache_lifetime_is_5_minutes(
    smoke, deferred_settings, prices
):
    settings = deferred_settings.model_copy(update={"prompt_cache_ttl": "5m"})
    # 12,900 tokens and 100 reply tokens: $0.0333 at the 5m rate ($0.0526 at 1h, over this cap): A is admitted
    probe, llm, _ = await _cache_probe(
        smoke,
        settings,
        [_cp_reply(0, 12_900, 0)],
        prices,
        gate=smoke.RequestGate(20, 0.04),
        chains=["f"],
        prefix="small",
    )

    assert len(llm.requests) == 1  # A went out; B (the spend so far plus its worst case) did not
    assert "worst case $0.0333" in probe.refused


def test_one_addition_after_the_compaction_may_name_new_tools_beside_every_tool_surfaced_before(smoke):
    """The turn after a compaction ranks tools of its own: they go in the same one message, beside the whole earlier
    list (R3 measured 19 earlier tools and 6 new ones in one addition, which the API accepted)."""
    surfaced = ("t5", "t6", WEATHER)
    ok = smoke.CompactionPair(
        block_first=True, surfaced_before=surfaced, additions_after=((*surfaced, "t8", "t9"),), accepted=True
    )
    two = smoke.CompactionPair(
        block_first=True, surfaced_before=surfaced, additions_after=(surfaced, ("t8",)), accepted=True
    )
    missing = smoke.CompactionPair(
        block_first=True, surfaced_before=surfaced, additions_after=(("t5", "t6", "t8"),), accepted=True
    )

    one = {n: next(c for c in smoke.pair_verdict(p).checks if c.name == "one addition") for n, p in
           (("ok", ok), ("two", two), ("missing", missing))}  # fmt: skip

    assert one["ok"].passed is True and "naming 5 tools" in one["ok"].detail
    assert one["two"].passed is False  # two messages are not one addition
    assert one["missing"].passed is False and "2 of the 3" in one["missing"].detail
