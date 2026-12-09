"""Tests for the cost baseline of scripts/smoke_llm.py (sdk-upgrade-deferred-tools, slice 1).

The agent, its registry and its provider are real; the provider is served by a fake transport, so
nothing reaches the network and no tool handler runs.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import pytest
from anthropic_sse import ScriptedAnthropic, serve_anthropic, text, tool_use

from pincer.config import Settings
from pincer.config.pricing import PriceTable, load_price_table
from pincer.core.agent import Agent
from pincer.tools.registry import ToolRegistry

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "smoke_llm.py"
_WEATHER = "openweathermap__get_current_weather"


class NetworkUsed(AssertionError):
    pass


def _no_network(*args: Any, **kwargs: Any) -> Any:
    raise NetworkUsed("a real HTTP transport was used")


@pytest.fixture(autouse=True)
def _guard_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fakes go through MockTransport; any real transport is a bug in the test or the script."""
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _no_network)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _no_network)
    # Both SDKs send through httpx2, which the two lines above do not reach
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _no_network)
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", _no_network)


@pytest.fixture(autouse=True)
def _restore_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A live baseline writes its isolation into os.environ; nothing of it may outlive a test."""
    for name in ("PINCER_DATABASE_URL", "PINCER_MAX_TOKENS"):
        monkeypatch.setenv(name, "placeholder")  # registers the undo, whether or not it was set before
        monkeypatch.delenv(name)


@pytest.fixture(scope="module")
def smoke() -> Any:
    spec = importlib.util.spec_from_file_location("smoke_llm_baseline_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while the script loads
    spec.loader.exec_module(module)
    return module


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST",
        "anthropic_api_key": "sk-ant-test",
        "openai_api_key": "",
        "default_provider": "anthropic",
        "default_model": "claude-sonnet-5-5",
        "anthropic_model": "claude-sonnet-5-5",
        "summary_model": "claude-haiku-5-5",
        "reasoning_effort": "",
        "thinking": "",
        "voice_turn_model": "",
        "memory_mcp_server": "memory",
    }
    return Settings(_env_file=None, **{**base, **overrides})  # type: ignore[call-arg]


def _usage(w5: int = 0, w1: int = 0, read: int = 0, out: int = 5, uncached: int = 10) -> dict[str, Any]:
    return {
        "input_tokens": uncached,
        "cache_creation_input_tokens": w5 + w1,
        "cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1},
        "cache_read_input_tokens": read,
        "output_tokens": out,
    }


# Request 1 writes the prefix (4000 tokens at the 1-hour rate); the rest read it back
_COLD = _usage(w5=300, w1=4000, read=0, out=40, uncached=12)
_WARM = _usage(w5=100, w1=0, read=4300, out=30, uncached=20)
_TOOL_STEP = ([tool_use("tu_1", _WEATHER, {"city": "Kyiv"})], "tool_use", _WARM)
_CONVERSATION = [
    ([text("Opera, the market, the old town.")], "end_turn", _COLD),
    ([text("The old town.")], "end_turn", _WARM),
    _TOOL_STEP,
    ([text("4C and light rain in Kyiv.")], "end_turn", _WARM),
    ([text("That is cold for now.")], "end_turn", _WARM),
    ([text("We planned Lviv, then checked Kyiv's weather.")], "end_turn", _WARM),
]


class Handlers:
    """The registry's tool handlers, recording any that really runs."""

    def __init__(self) -> None:
        self.ran: list[str] = []

    def register(self, registry: ToolRegistry, name: str, description: str) -> None:
        async def handler(**_: Any) -> str:
            self.ran.append(name)
            return "REAL HANDLER RAN"

        registry.register(
            name=name,
            description=description,
            handler=handler,
            parameters={"type": "object", "properties": {}, "required": []},
        )


def _registry(handlers: Handlers) -> ToolRegistry:
    registry = ToolRegistry()
    handlers.register(registry, "file_read", "Read a file")
    handlers.register(registry, "websearch__search", "Search the web")
    handlers.register(registry, _WEATHER, "Current weather for a city")
    handlers.register(registry, "memory__recall", "Recall a memory")
    return registry


async def _core(smoke, llm: ScriptedAnthropic, session_manager, cost_tracker, registry: ToolRegistry, settings=None):
    async def close() -> None:
        return None

    agent = Agent(settings or _settings(), llm.provider, session_manager, cost_tracker, registry)
    return smoke.BaselineCore(agent=agent, tools=registry, mcp_manager=None, close=close)


@pytest.fixture
def prices(tmp_path: Path) -> PriceTable:
    """The shipped pincer.toml rates alone: the owner's pincer.local.toml never decides a test."""
    config = tmp_path / "pricing"
    config.mkdir()
    (config / "pincer.toml").write_text((_SCRIPT.parents[1] / "pincer.toml").read_text())
    return load_price_table(config)


def _gate(smoke, limit: int = 20, max_cost: float = 5.0) -> Any:
    return smoke.RequestGate(limit, max_cost)


def fake_tokens(body: dict[str, Any]) -> int:
    """What the fake token counter answers: a fixed 50 for the one message, 300 of tool-use overhead when any
    tool is declared, the characters of every tool's name and description, and of the system prompt."""
    tools = body.get("tools") or []
    system = body.get("system") or []
    overhead = 300 + sum(len(t["name"]) + len(t["description"]) for t in tools) if tools else 0
    return 50 + overhead + sum(len(block["text"]) for block in system)


class CountingTransport:
    """Serves `/v1/messages/count_tokens` itself (recording each body) and leaves the rest to the scripted API."""

    def __init__(self, llm: ScriptedAnthropic) -> None:
        self.llm = llm
        self.bodies: list[dict[str, Any]] = []

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        if not request.url.path.endswith("/count_tokens"):
            return await self.llm._serve(request)
        body = json.loads(request.content)
        self.bodies.append(body)
        return httpx2.Response(200, json={"input_tokens": fake_tokens(body)})


def _install_counting(llm: ScriptedAnthropic) -> CountingTransport:
    counting = CountingTransport(llm)
    serve_anthropic(llm.provider, counting)
    return counting


async def _run(
    smoke, scripted, session_manager, cost_tracker, prices, *, nonce="n0nce", registry=None, handlers=None, gate=None,
    mcp=None,
):  # fmt: skip
    handlers = handlers or Handlers()
    settings = _settings()
    async with ScriptedAnthropic(settings, scripted) as llm:
        counting = _install_counting(llm)
        core = await _core(smoke, llm, session_manager, cost_tracker, registry or _registry(handlers), settings)
        if mcp is not None:
            from pincer.tools.selection import ToolSelector

            core.mcp_manager = mcp
            core.agent.tool_selector = ToolSelector(mcp, settings)
        baseline = await smoke.run_baseline(
            core,
            settings,
            gate=gate or _gate(smoke),
            nonce=nonce,
            prices=prices,
            emit=lambda _line: None,
        )
    llm.counts = counting.bodies  # type: ignore[attr-defined]
    return baseline, llm, handlers


async def test_a_five_turn_conversation_is_reported_request_by_request(smoke, session_manager, cost_tracker, prices):
    baseline, _, _ = await _run(smoke, _CONVERSATION, session_manager, cost_tracker, prices)

    # 5 user turns, 6 requests: turn 3 calls a tool and the loop sends its result back
    assert [r.turn for r in baseline.requests] == [1, 2, 3, 3, 4, 5]
    first = baseline.requests[0]
    assert (
        first.usage.input_tokens,
        first.usage.cache_write_5m_tokens,
        first.usage.cache_write_1h_tokens,
        first.usage.cache_read_tokens,
        first.usage.output_tokens,
    ) == (12, 300, 4000, 0, 40)
    # sonnet-5-5 per MTok: input 2.0, 5m write 2.5, 1h write 4.0, read 0.1, output 10.0
    assert first.cost_usd == pytest.approx((12 * 2.0 + 300 * 2.5 + 4000 * 4.0 + 40 * 10.0) / 1e6)
    later = (20 * 2.0 + 100 * 2.5 + 4300 * 0.1 + 30 * 10.0) / 1e6
    assert baseline.requests[1].cost_usd == pytest.approx(later)
    assert baseline.turn_costs[3] == pytest.approx(2 * later)
    assert baseline.total_cost == pytest.approx(first.cost_usd + 5 * later)
    assert [r.tools_called for r in baseline.requests] == [(), (), (_WEATHER,), (), (), ()]


def _tool_results(body: dict[str, Any]) -> list[str]:
    """The text of every tool_result block in a request body."""
    found: list[str] = []
    for message in body["messages"]:
        if not isinstance(message["content"], list):
            continue
        for block in message["content"]:
            if block.get("type") == "tool_result":
                content = block["content"]
                found.append(content if isinstance(content, str) else "".join(b.get("text", "") for b in content))
    return found


async def test_no_tool_is_executed_and_the_canned_result_reaches_the_model(
    smoke, session_manager, cost_tracker, prices
):
    baseline, llm, handlers = await _run(smoke, _CONVERSATION, session_manager, cost_tracker, prices)

    assert baseline.requests[2].tools_called == (_WEATHER,)  # precondition: the model did call a tool
    assert handlers.ran == []  # the real handler never ran
    sent_back = _tool_results(llm.requests[3])  # the request that follows the tool call
    assert len(sent_back) == 1
    assert "light rain" in sent_back[0] and "REAL HANDLER RAN" not in sent_back[0]


async def test_the_nonce_marks_the_first_tool_only_and_never_changes_during_a_run(
    smoke, session_manager, cost_tracker, prices
):
    handlers = Handlers()
    original = [(t["name"], t["description"]) for t in _registry(handlers).get_schemas()]

    _, first, _ = await _run(smoke, _CONVERSATION, session_manager, cost_tracker, prices, nonce="aaaa1111")
    _, second, _ = await _run(smoke, _CONVERSATION, session_manager, cost_tracker, prices, nonce="bbbb2222")

    assert len(first.requests) == 6  # precondition: every request of the run is checked
    for request in first.requests:
        sent = [(t["name"], t["description"]) for t in request["tools"]]
        assert [name for name, _ in sent] == [name for name, _ in original]
        assert sent[0][1].startswith(original[0][1]) and "aaaa1111" in sent[0][1][len(original[0][1]) :]
        assert sent[1:] == original[1:]  # nothing but the first tool differs from the registry
    assert {r["tools"][0]["description"] for r in first.requests} == {first.requests[0]["tools"][0]["description"]}
    # a second run is a different prefix, so it cannot read the first run's cache
    assert second.requests[0]["tools"][0]["description"] != first.requests[0]["tools"][0]["description"]
    assert "bbbb2222" in second.requests[0]["tools"][0]["description"]


@pytest.mark.parametrize(
    ("first_usage", "cold"),
    [
        (_COLD, True),
        (_usage(w1=1000, read=3000), False),  # part of the prefix was read: another run's cache is warm
        (_usage(w5=0, w1=0, read=4300), False),  # fully warm
        (_usage(), False),  # nothing written: caching is off, so the numbers are not a cache baseline
    ],
)
async def test_a_baseline_is_cold_only_when_request_one_wrote_the_cache_and_read_none(
    smoke, session_manager, cost_tracker, prices, first_usage, cold
):
    scripted = [([text("Opera.")], "end_turn", first_usage), *_CONVERSATION[1:]]

    baseline, _, _ = await _run(smoke, scripted, session_manager, cost_tracker, prices)

    assert len(baseline.requests) == 6  # precondition: the whole conversation ran
    assert baseline.cold is cold


async def test_a_model_that_keeps_calling_tools_is_cut_off_at_the_request_limit(
    smoke, session_manager, cost_tracker, prices
):
    runaway = [_TOOL_STEP] * 12  # more than the agent's own 10-iteration cap: only the gate can stop it earlier

    baseline, llm, _ = await _run(smoke, runaway, session_manager, cost_tracker, prices, gate=_gate(smoke, limit=4))

    assert len(llm.requests) == 4  # exactly the limit reached the API; the fifth was refused before sending
    assert len(baseline.requests) == 4  # the requests that did go out are still reported
    assert "request limit of 4" in baseline.refused


async def test_the_run_stops_before_the_request_that_would_pass_the_spend_cap(
    smoke, session_manager, cost_tracker, prices
):
    # request 1 costs $0.017174 and each later one $0.00102: the cap of $0.02 is passed by request 4
    gate = _gate(smoke, max_cost=0.02)

    baseline, llm, _ = await _run(smoke, _CONVERSATION, session_manager, cost_tracker, prices, gate=gate)

    assert len(llm.requests) == 4
    assert "spend cap" in baseline.refused
    assert baseline.total_cost == pytest.approx(0.017174 + 3 * 0.00102)


async def test_a_run_inside_its_limits_is_not_refused(smoke, session_manager, cost_tracker, prices):
    baseline, _, _ = await _run(
        smoke, _CONVERSATION, session_manager, cost_tracker, prices, gate=_gate(smoke, 13, 1.0)
    )  # 6 requests + 7 counts

    assert len(baseline.requests) == 6  # precondition: all of it ran
    assert baseline.refused == ""


class FakeMcp:
    """An MCP manager as the census and the selector see it."""

    def __init__(self, servers: list[dict[str, Any]], registered: dict[str, list[str]]) -> None:
        self._servers = servers
        self._registered = registered

    async def list_servers(self) -> list[dict[str, Any]]:
        return self._servers

    def tool_names(self, server: str) -> list[str]:
        return self._registered.get(server, [])


def _server(name: str, *, connected: bool = True, enabled: bool = True, tools: int = 0) -> dict[str, Any]:
    return {"name": name, "enabled": enabled, "connected": connected, "tool_count": tools if connected else 0}


def _census_registry() -> ToolRegistry:
    handlers = Handlers()
    registry = ToolRegistry()
    for name in (
        "file_read", "send_file", "schedule_create", "load_skill", "memory__remember", "memory__recall",
        "websearch__search",
    ):  # fmt: skip
        handlers.register(registry, name, name)
    return registry


async def test_the_census_counts_tools_servers_and_the_always_included_set(smoke):
    from pincer.tools.selection import ToolSelector

    settings = _settings(memory_mcp_server="memory", tool_selection_max=3, tool_selection_headroom=1)
    mcp = FakeMcp(
        [
            _server("memory", tools=2),
            _server("websearch", tools=1),
            _server("ms365", connected=False),
            _server("sqlite_vec_memory", enabled=False),
        ],
        {"memory": ["memory__remember", "memory__recall"], "websearch": ["websearch__search"]},
    )
    registry = _census_registry()

    census = await smoke.registry_census(registry, mcp, ToolSelector(mcp, settings))

    assert census.tool_count == 7
    assert census.servers == {"memory": 2, "websearch": 1, "ms365": None}
    assert census.disabled == ("sqlite_vec_memory",)
    # the default tools that are registered (send_file, schedule_create, load_skill) and every memory tool
    assert sorted(census.always_included) == [
        "load_skill",
        "memory__recall",
        "memory__remember",
        "schedule_create",
        "send_file",
    ]
    # 7 tools is above the cap of 3, and selection applies on every provider (this one is Anthropic-only)
    assert settings.default_provider == "anthropic"
    assert settings.fallback_providers == []
    assert census.selection_applies is True


async def test_the_census_says_selection_does_not_apply_to_a_registry_within_the_cap(smoke):
    from pincer.tools.selection import ToolSelector

    registry = _census_registry()
    settings = _settings(memory_mcp_server="memory", tool_selection_max=7, tool_selection_headroom=1)

    census = await smoke.registry_census(registry, None, ToolSelector(None, settings))

    assert census.tool_count == 7  # precondition: exactly the cap
    assert census.selection_applies is False  # control: the instrument can say False


async def test_the_census_reports_a_memory_server_that_is_not_connected_without_failing(smoke):
    from pincer.tools.selection import ToolSelector

    settings = _settings(memory_mcp_server="memory")
    mcp = FakeMcp([_server("memory", connected=False)], {})  # connected servers only register tools

    census = await smoke.registry_census(_census_registry(), mcp, ToolSelector(mcp, settings))

    assert census.servers == {"memory": None}
    assert sorted(census.always_included) == ["load_skill", "schedule_create", "send_file"]  # defaults only


async def test_the_census_works_without_any_mcp_manager_or_selector(smoke):
    census = await smoke.registry_census(_census_registry(), None, None)

    assert census.tool_count == 7
    assert census.servers == {} and census.always_included == ()
    assert census.selection_applies is False


async def test_a_registry_without_the_topic_change_tool_is_refused_before_anything_is_sent(
    smoke, session_manager, cost_tracker, prices
):
    handlers = Handlers()
    registry = ToolRegistry()
    handlers.register(registry, "file_read", "Read a file")  # no openweathermap__ tool

    with pytest.raises(smoke.BaselineRefused, match="openweathermap__"):
        # nothing is scripted: a request reaching the transport would fail the test with another error
        await _run(smoke, [], session_manager, cost_tracker, prices, registry=registry)


def _shape(body: dict[str, Any]) -> tuple[bool, bool, tuple[str, ...]]:
    """(carries a system prompt, carries tools, the tool names) of a count_tokens body."""
    return "system" in body, "tools" in body, tuple(t["name"] for t in body.get("tools", []))


async def test_tools_and_system_prompt_are_counted_separately_by_the_api(smoke, session_manager, cost_tracker, prices):
    mcp = FakeMcp([_server("memory", tools=1)], {"memory": ["memory__recall"]})

    baseline, llm, _ = await _run(smoke, _CONVERSATION, session_manager, cost_tracker, prices, nonce="n0nce", mcp=mcp)

    assert baseline.split is not None  # precondition: the counts were taken
    sent = llm.requests[0]  # request 1 as it went over the wire
    names = tuple(t["name"] for t in sent["tools"])
    system_text = sent["system"][0]["text"]
    shapes = sorted(_shape(b) for b in llm.counts)
    assert len(llm.counts) == 8
    assert shapes == sorted(
        [
            (False, False, ()),  # the message alone
            (False, True, names),  # tools as sent: never with the system prompt
            (False, True, names),  # the same tools without the nonce
            (True, False, ()),  # the system prompt: never with the tools
            (True, True, names),  # both, with the first message alone
            (True, True, names),  # the request as sent (its addition messages included; none in list mode)
            (False, True, ("noop",)),  # the fixed overhead of declaring any tool
            (False, True, ("memory__recall",)),  # the always-included set
        ]
    )
    system_only = next(b for b in llm.counts if _shape(b)[:2] == (True, False))
    assert system_only["system"][0]["text"] == system_text
    # the numbers are the API's answers for those bodies, differenced against the message alone
    split = baseline.split
    assert split.empty == 50
    assert split.system_tokens == len(system_text)
    registry_chars = sum(len(t["name"]) + len(t["description"]) for t in _registry(Handlers()).get_schemas())
    assert split.tools_tokens == 300 + registry_chars
    # the memory tool is the first core tool, so it carries the nonce (not the registry's first tool)
    (marked,) = [t for t in sent["tools"] if "n0nce" in t["description"]]
    assert marked["name"] == "memory__recall"
    assert split.nonce_tokens == len(marked["description"]) - len("Recall a memory")
    assert split.always_tokens == 300 + len("memory__recall") + len("Recall a memory")
    assert split.floor_tokens > 300  # the overhead, plus the one trivial tool
    assert baseline.reconciliation == split.full - 4312  # request 1's real prompt: 12 + 300 + 4000 + 0


def _never_build_core(*args: Any) -> Any:
    raise AssertionError("a real core was built")


def test_dry_run_lists_every_baseline_request_and_sends_nothing(smoke, capsys, monkeypatch):
    monkeypatch.setattr(httpx.AsyncClient, "send", _no_network)
    monkeypatch.setattr(httpx.Client, "send", _no_network)
    monkeypatch.setattr(httpx2.AsyncClient, "send", _no_network)
    monkeypatch.setattr(httpx2.Client, "send", _no_network)

    code = smoke.main(["--cost-baseline", "--dry-run"], settings=_settings(), build_core=_never_build_core)

    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if "check=cost-baseline" in line]
    assert code == 0
    assert len(lines) == 14  # 5 turns + the tool result's follow-up on turn 3, then 8 free token counts
    assert sum("kind=count_tokens" in line for line in lines) == 8
    paid = [line for line in lines if "kind=" not in line]
    assert len(paid) == 6 and all(line.startswith("anthropic:claude-sonnet-5-5 ") for line in paid)
    assert all("max_tokens=16000" in line for line in paid)
    assert [line.split(" check=")[1].split(" ")[0] for line in lines] == [
        "cost-baseline/turn-1",
        "cost-baseline/turn-2",
        "cost-baseline/turn-3",
        "cost-baseline/turn-3-tool-result",  # in the order the real loop sends them
        "cost-baseline/turn-4",
        "cost-baseline/turn-5",
        "cost-baseline/count-message-alone",
        "cost-baseline/count-tools-as-sent",
        "cost-baseline/count-tools-without-nonce",
        "cost-baseline/count-system-prompt",
        "cost-baseline/count-tools-and-system-prompt",
        "cost-baseline/count-one-trivial-tool",
        "cost-baseline/count-always-included-tools",
        "cost-baseline/count-request-as-sent",
    ]
    assert "14 requests" in out and "nothing was sent" in out


def test_a_baseline_plan_over_the_request_ceiling_is_refused_before_anything_is_built(
    smoke, capsys, monkeypatch, tmp_path
):
    monkeypatch.setattr(smoke, "MAX_LIVE_REQUESTS", 13)  # the plan is 14

    code = smoke.main(
        ["--cost-baseline", "--out-dir", str(tmp_path)], settings=_settings(), build_core=_never_build_core
    )

    captured = capsys.readouterr()
    assert code == 2
    assert "Refusing to run: 14 requests" in captured.err
    assert captured.out == ""


def test_a_dry_run_over_the_request_ceiling_says_it_would_be_refused(smoke, capsys, monkeypatch):
    monkeypatch.setattr(smoke, "MAX_LIVE_REQUESTS", 13)

    code = smoke.main(["--cost-baseline", "--dry-run"], settings=_settings(), build_core=_never_build_core)

    assert code == 2
    assert "14 requests" in capsys.readouterr().out


def test_a_live_run_is_refused_when_its_database_is_not_the_scratch_one(smoke, capsys, monkeypatch, tmp_path):
    secret_url = "postgresql://owner:hunter2secret@db.example.invalid:5432/pincer"
    monkeypatch.setenv("PINCER_DATABASE_URL", secret_url)
    monkeypatch.setattr(smoke, "isolate_environment", lambda out_dir: None)  # isolation did not take effect

    code = smoke.main(["--census", "--out-dir", str(tmp_path)], settings=_settings(), build_core=_never_build_core)

    out = capsys.readouterr().out
    assert code == 1
    assert "FAIL  database" in out
    assert "hunter2secret" not in out and "db.example.invalid" not in out  # the owner's URL is never printed


class FakeCoreBuilder:
    """`build_core=` for the script: hands out one core and records how it was asked for and shut down."""

    def __init__(self, smoke, core_factory) -> None:
        self.smoke = smoke
        self.core_factory = core_factory
        self.asked: list[tuple[Any, Path]] = []
        self.closed = 0

    async def __call__(self, settings: Settings, out_dir: Path) -> Any:
        self.asked.append((settings, out_dir))
        mcp = FakeMcp(
            [_server("memory", tools=2), _server("ms365", connected=False), _server("old", enabled=False)],
            {"memory": ["memory__remember", "memory__recall"]},
        )
        registry = _census_registry()

        async def close() -> None:
            self.closed += 1

        from pincer.tools.selection import ToolSelector

        agent = SimpleNamespace(tool_selector=ToolSelector(mcp, settings))
        return self.smoke.BaselineCore(agent=agent, tools=registry, mcp_manager=mcp, close=close)


def test_census_isolates_the_run_and_lists_what_the_registry_holds_without_any_request(
    smoke, capsys, monkeypatch, tmp_path
):
    builder = FakeCoreBuilder(smoke, None)

    code = smoke.main(["--census", "--out-dir", str(tmp_path)], settings=_settings(), build_core=builder)

    out = capsys.readouterr().out
    assert code == 0
    assert builder.asked[0][1] == tmp_path and builder.closed == 1  # built for the scratch dir, then shut down
    assert os.environ["PINCER_DATABASE_URL"] == f"sqlite:///{tmp_path / 'baseline.db'}"
    assert os.environ["PINCER_MAX_TOKENS"] == "16000"
    assert "tools registered: 7" in out
    assert "always-included: 5" in out and "selection applies: no" in out
    assert "memory: 2 tools" in out and "ms365: NOT CONNECTED" in out and "old: disabled" in out


class AgentCoreBuilder:
    """`build_core=` for a whole baseline: a real agent over the scripted API, as `build_real_core` builds one."""

    def __init__(self, smoke, scripted, session_manager, cost_tracker) -> None:
        self.smoke, self.scripted = smoke, scripted
        self.session_manager, self.cost_tracker = session_manager, cost_tracker
        self.llm: ScriptedAnthropic | None = None

    async def __call__(self, settings: Settings, out_dir: Path) -> Any:
        self.llm = ScriptedAnthropic(settings, self.scripted)
        await self.llm.__aenter__()
        counting = _install_counting(self.llm)
        self.llm.counts = counting.bodies  # type: ignore[attr-defined]
        mcp = FakeMcp([_server("memory", tools=1)], {"memory": ["memory__recall"]})
        core = await _core(
            self.smoke, self.llm, self.session_manager, self.cost_tracker, _registry(Handlers()), settings
        )
        from pincer.tools.selection import ToolSelector

        core.mcp_manager = mcp
        core.agent.tool_selector = ToolSelector(mcp, settings)
        close = core.close

        async def shut_down() -> None:
            await close()
            await self.llm.__aexit__(None, None, None)  # type: ignore[union-attr]

        core.close = shut_down
        return core


def _live(smoke, monkeypatch, prices, scripted, session_manager, cost_tracker):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    monkeypatch.setattr(
        smoke, "source_state", lambda repo: {"head": "abc1234", "base": "def5678", "src_identical": True}
    )
    return AgentCoreBuilder(smoke, scripted, session_manager, cost_tracker)


def test_a_live_baseline_prints_each_request_the_split_and_the_cold_proof(
    smoke, capsys, monkeypatch, tmp_path, session_manager, cost_tracker, prices
):
    builder = _live(smoke, monkeypatch, prices, _CONVERSATION, session_manager, cost_tracker)

    code = smoke.main(["--cost-baseline", "--out-dir", str(tmp_path)], settings=_settings(), build_core=builder)

    out = capsys.readouterr().out
    assert code == 0, out
    assert "cold cache: yes (request 1 wrote 4300 tokens, read 0)" in out
    # tools and system prompt are separate lines, each a count from the API
    registry_chars = sum(len(t["name"]) + len(t["description"]) for t in _registry(Handlers()).get_schemas())
    system_chars = len(builder.llm.requests[0]["system"][0]["text"])
    assert f"tools block: {300 + registry_chars} tokens" in out  # the API's count of the tools, the fake's formula
    assert f"system prompt: {system_chars} tokens" in out  # a separate line with its own count
    assert "counted vs billed (request 1):" in out
    for line in (
        "turn 1 request 1: ",
        "turn 3 request 3: ",
        "turn 3 request 4: ",
        "turn 5 request 6: ",
    ):
        assert line in out
    assert "tools: openweathermap__get_current_weather" in out
    assert "total, 5 turns / 6 requests: $0.022274" in out


def test_the_saved_json_keeps_the_raw_api_usage_and_no_prompt_text(
    smoke, capsys, monkeypatch, tmp_path, session_manager, cost_tracker, prices
):
    builder = _live(smoke, monkeypatch, prices, _CONVERSATION, session_manager, cost_tracker)

    code = smoke.main(["--cost-baseline", "--out-dir", str(tmp_path)], settings=_settings(), build_core=builder)

    out = capsys.readouterr().out
    assert code == 0, out
    (path,) = tmp_path.glob("baseline-*.json")
    assert f"saved: {path}" in out
    raw_text = path.read_text()
    document = json.loads(raw_text)
    first = document["requests"][0]
    # the usage exactly as the API object reported it, nested cache_creation included
    assert first["raw_usage"]["cache_creation"]["ephemeral_1h_input_tokens"] == 4000
    assert first["raw_usage"]["cache_read_input_tokens"] == 0
    assert [r["turn"] for r in document["requests"]] == [1, 2, 3, 3, 4, 5]
    assert document["meta"]["nonce"] in out and document["meta"]["source"]["head"] == "abc1234"
    assert document["split"]["tools_tokens"] > 0 and document["split"]["system_tokens"] > 0
    assert document["cold"] is True and document["refused"] == ""
    system_text = builder.llm.requests[0]["system"][0]["text"]
    assert len(system_text) > 20 and system_text not in raw_text  # precondition on length; the text is never saved
    assert first["system_sha256"] and first["tools_sha256"]


def test_a_warm_first_request_makes_the_baseline_invalid_and_fails_the_run(
    smoke, capsys, monkeypatch, tmp_path, session_manager, cost_tracker, prices
):
    scripted = [([text("Opera.")], "end_turn", _usage(w1=1000, read=3000)), *_CONVERSATION[1:]]
    builder = _live(smoke, monkeypatch, prices, scripted, session_manager, cost_tracker)

    code = smoke.main(["--cost-baseline", "--out-dir", str(tmp_path)], settings=_settings(), build_core=builder)

    out = capsys.readouterr().out
    assert code == 1
    assert "cold cache: NO, INVALID BASELINE (request 1 wrote 1000 tokens and read 3000)" in out
    assert json.loads(next(tmp_path.glob("baseline-*.json")).read_text())["cold"] is False  # still saved, flagged


def test_a_run_cut_off_by_its_limits_fails_and_says_why(
    smoke, capsys, monkeypatch, tmp_path, session_manager, cost_tracker, prices
):
    builder = _live(smoke, monkeypatch, prices, [_TOOL_STEP] * 40, session_manager, cost_tracker)

    code = smoke.main(["--cost-baseline", "--out-dir", str(tmp_path)], settings=_settings(), build_core=builder)

    out = capsys.readouterr().out
    assert code == 1
    assert "REFUSED: request limit of 17 reached" in out  # the plan's 14 + 3 slack
    assert len(builder.llm.requests) == 17


def _git(repo: Path, *args: str) -> str:
    import subprocess

    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=env
    ).stdout.strip()  # noqa: S603, S607


def test_source_state_says_whether_the_shipped_code_still_equals_the_base(smoke, tmp_path):
    repo = tmp_path / "repo"
    for name in ("src/pincer/a.py", "scripts/s.py", "pincer.toml", "uv.lock", "pyproject.toml"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("v1\n")
    _git(repo, "init", "-q", "-b", "base")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "branch", "start")  # `start` stays here while `base` (the checked-out branch) moves on
    (repo / "scripts/s.py").write_text("tooling changed\n")  # the baseline's own commit: not shipped code
    _git(repo, "commit", "-qam", "tooling")

    same = smoke.source_state(repo, "start")

    assert same["head"] == _git(repo, "rev-parse", "--short", "HEAD") and same["base"] == _git(
        repo, "rev-parse", "--short", "start"
    )
    assert same["head"] != same["base"]  # precondition: HEAD is ahead of the base
    assert same["src_identical"] is True

    (repo / "src/pincer/a.py").write_text("v2\n")
    changed = smoke.source_state(repo, "start")

    assert changed["src_identical"] is False
    assert "src/pincer/a.py" in changed["diff_stat"]


@pytest.mark.parametrize(
    ("overrides", "complaint"),
    [
        ({"default_model": "claude-haiku-5-5", "anthropic_model": "claude-haiku-5-5"}, "claude-haiku-5-5"),
        ({"default_provider": "openai", "openai_api_key": "sk-x"}, "default provider is 'openai'"),
        (
            {
                "default_provider": "azure",
                "anthropic_compatible_provider": "azure",
                "anthropic_compatible_base_url": "https://foundry.example.invalid/anthropic",
            },
            "default provider is 'azure'",
        ),
    ],
)
@pytest.mark.parametrize("flags", [["--dry-run"], ["--census"]])
def test_a_baseline_for_another_model_or_endpoint_is_refused_before_anything_runs(
    smoke, capsys, tmp_path, overrides, complaint, flags
):
    argv = ["--cost-baseline", *flags, *(["--out-dir", str(tmp_path)] if "--census" in flags else [])]

    code = smoke.main(argv, settings=_settings(**overrides), build_core=_never_build_core)

    out = capsys.readouterr().out
    assert code == 1
    assert "FAIL  baseline target: " in out and complaint in out
    assert "check=cost-baseline" not in out  # no plan is printed for a target that cannot be measured
    assert "foundry.example.invalid" not in out


@pytest.mark.parametrize("out_dir", [[], ["--out-dir", "relative/scratch"]])
def test_a_live_baseline_needs_an_absolute_out_dir(smoke, capsys, out_dir):
    with pytest.raises(SystemExit) as exit_info:
        smoke.main(["--cost-baseline", *out_dir], settings=_settings(), build_core=_never_build_core)

    assert exit_info.value.code == 2
    assert "--out-dir DIR, an absolute path" in capsys.readouterr().err
