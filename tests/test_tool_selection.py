"""Tests for ToolSelector — per-turn tool budget with RAG ranking on the memory MCP server."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from pincer.tools.selection import ToolSelector

if TYPE_CHECKING:
    from pincer.config import Settings
    from pincer.mcp.manager import MCPClientManager

MEMORY_TOOLS = [f"sqlite_vec_memory__memory_{op}" for op in ("store", "search", "list", "get", "delete", "update")]
HEAD = ["make_phone_call", "send_file", "schedule_list", *MEMORY_TOOLS]


@dataclass
class FakeResult:
    structured_content: dict[str, Any]
    is_error: bool = False
    content: list[Any] = field(default_factory=list)


class FakeIndexSession:
    """In-memory imitation of the server's tool_index_sync / tool_index_search."""

    def __init__(self, ranking: list[str] | None = None, *, has_index: bool = True) -> None:
        self.ranking = ranking or []
        index_tools = ["tool_index_sync", "tool_index_search"] if has_index else []
        self.tools = [SimpleNamespace(name=n) for n in ["memory_store", *index_tools]]
        self.version = ""
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail: Exception | None = None
        self.search_delay = 0.0
        self.sync_gate: asyncio.Event | None = None

    async def call_tool(self, name: str, args: dict[str, Any]) -> FakeResult:
        self.calls.append((name, args))
        if self.fail is not None:
            raise self.fail
        if name == "tool_index_sync":
            if self.sync_gate is not None:
                await self.sync_gate.wait()
            self.version = args["version"]
            return FakeResult({"version": self.version, "added": len(args["tools"])})
        await asyncio.sleep(self.search_delay)
        if args["version"] != self.version:
            return FakeResult({"stale": True, "results": []})
        return FakeResult(
            {"stale": False, "results": [{"name": n, "distance": 0.1} for n in self.ranking[: args["k"]]]}
        )

    def count(self, name: str) -> int:
        return sum(1 for n, _ in self.calls if n == name)


class FakeManager:
    def __init__(self, session: FakeIndexSession, memory_tools: list[str] = MEMORY_TOOLS) -> None:
        self.session = session
        self.memory_tools = memory_tools
        self.connected = True

    async def get_session(self, name: str) -> FakeIndexSession:
        assert name == "sqlite_vec_memory"
        if not self.connected:
            raise ValueError("MCP server 'sqlite_vec_memory' not connected. Available: []")
        return self.session

    def tool_names(self, name: str) -> list[str]:
        return self.memory_tools if name == "sqlite_vec_memory" else []  # registered whether or not it is up

    def has_tool(self, server: str, tool: str) -> bool:
        return server == "sqlite_vec_memory" and self.connected and any(t.name == tool for t in self.session.tools)


def _selector(manager: FakeManager | None, settings: Settings) -> ToolSelector:
    return ToolSelector(cast("MCPClientManager | None", manager), settings)


def _schemas(names: list[str]) -> list[dict[str, Any]]:
    return [{"name": n, "description": f"{n} tool", "input_schema": {"type": "object"}} for n in names]


def _registry_names() -> list[str]:
    """189 tools with make_phone_call at index 141, like the production instance."""
    names = [f"filler_{i:03d}" for i in range(189 - 1 - len(MEMORY_TOOLS) - 2)]
    names = names[:141] + ["make_phone_call"] + names[141:]
    return names + ["send_file", "schedule_list"] + MEMORY_TOOLS


def _names(schemas: list[dict[str, Any]]) -> list[str]:
    return [s["name"] for s in schemas]


def _fallback_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("Tool selection without ranking")]


@pytest.fixture(params=["anthropic", "openai"])
def selection_settings(settings: Settings, request: pytest.FixtureRequest) -> Settings:
    """The shared settings on each wire (selection is the same on both), with the cap at its upper bound and
    no headroom, so a selection fills the whole cap (the headroom has its own tests)."""
    return settings.model_copy(
        update={"default_provider": request.param, "tool_selection_max": 127, "tool_selection_headroom": 0}
    )


async def test_without_a_wire_that_caps_the_tools_selection_waits_for_the_memory_server_to_be_connected(
    selection_settings: Settings,
) -> None:
    """A deployment whose only provider takes any number of tools selects only where it can rank: a memory
    server that failed to start sends every tool, and one that connects later turns selection on from then."""
    manager = FakeManager(FakeIndexSession())
    selector = ToolSelector(cast("MCPClientManager", manager), selection_settings, unranked_ok=False)
    schemas = _schemas(_registry_names())
    assert len(schemas) > selection_settings.tool_selection_max  # precondition: over the cap

    manager.connected = False  # failed at boot
    assert selector.applies(schemas) is False
    assert await selector.select(schemas, "hello") is schemas  # every tool, in the registry's order

    manager.connected = True  # the health loop connected it later
    assert selector.applies(schemas) is True
    assert len(await selector.select(schemas, "hello")) < len(schemas)

    manager.connected = False  # a drop later in the run does not change a conversation's list under it
    assert selector.applies(schemas) is True


async def test_a_memory_server_without_the_tool_index_does_not_let_the_selector_apply(
    selection_settings: Settings,
) -> None:
    """It is connected and has ordinary tools, but nothing to rank with (an older image): a deployment that
    selects only where it can rank keeps sending every tool, instead of cutting the registry in order."""
    manager = FakeManager(FakeIndexSession(has_index=False))
    selector = ToolSelector(cast("MCPClientManager", manager), selection_settings, unranked_ok=False)
    schemas = _schemas(_registry_names())
    assert len(schemas) > selection_settings.tool_selection_max  # precondition: over the cap

    assert selector.applies(schemas) is False
    assert await selector.select(schemas, "hello") is schemas


def test_a_selector_waiting_for_the_memory_server_says_so_once_until_it_connects(
    selection_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    manager = FakeManager(FakeIndexSession())
    manager.connected = False
    selector = ToolSelector(cast("MCPClientManager", manager), selection_settings, unranked_ok=False)
    schemas = _schemas(_registry_names())
    said = "memory MCP server not connected: sending every tool as a list (no deferred mode) until it connects"

    with caplog.at_level(logging.DEBUG, logger="pincer.tools.selection"):
        for _ in range(3):  # three turns
            assert selector.applies(schemas) is False

    infos = [r for r in caplog.records if r.levelno == logging.INFO and r.getMessage() == said]
    assert len(infos) == 1  # said once, at INFO
    assert sum(r.getMessage() == said for r in caplog.records) == 3  # the repeats go to debug
    caplog.clear()

    manager.connected = True  # it connects, and drops again before the next episode would matter
    with caplog.at_level(logging.DEBUG, logger="pincer.tools.selection"):
        assert selector.applies(schemas) is True
    assert not [r for r in caplog.records if r.getMessage() == said]


@pytest.mark.parametrize("manager", [None, "disconnected"], ids=["no-manager", "server-down"])
async def test_a_selector_that_may_select_unranked_applies_above_the_cap_whatever_the_server(
    selection_settings: Settings, manager: str | None
) -> None:
    fake = None
    if manager is not None:
        fake = FakeManager(FakeIndexSession())
        fake.connected = False
    selector = ToolSelector(cast("MCPClientManager | None", fake), selection_settings)  # the default
    assert selector.applies(_schemas(_registry_names())) is True


async def test_at_or_below_limit_returns_schemas_unchanged(selection_settings: Settings) -> None:
    session = FakeIndexSession()
    schemas = _schemas([f"t{i}" for i in range(127)])
    assert (await _selector(FakeManager(session), selection_settings).select(schemas, "hello")) is schemas
    assert session.calls == []


async def test_start_sync_warms_the_index_on_an_anthropic_only_deployment(settings: Settings) -> None:
    session = FakeIndexSession(["filler_150"])
    selector = _selector(FakeManager(session), settings)
    schemas = _schemas(_registry_names())
    assert settings.default_provider == "anthropic"
    assert settings.fallback_providers == []  # precondition: no OpenAI-wire provider anywhere

    selector.start_sync(schemas)
    await asyncio.sleep(0)

    assert session.count("tool_index_sync") == 1


async def test_start_sync_leaves_the_index_alone_for_a_registry_at_the_cap(settings: Settings) -> None:
    session = FakeIndexSession(["filler_150"])
    selector = _selector(FakeManager(session), settings)
    schemas = _schemas([f"t{i}" for i in range(settings.tool_selection_max)])  # nothing to trim

    selector.start_sync(schemas)
    await asyncio.sleep(0)

    assert session.calls == []


async def test_an_openai_failover_selects_what_an_anthropic_only_deployment_selects(settings: Settings) -> None:
    settings = settings.model_copy(update={"tool_selection_max": 127, "tool_selection_headroom": 27})
    failover = settings.model_copy(update={"fallback_providers": ["openai"]})
    schemas = _schemas(_registry_names())

    only = await _selector(FakeManager(FakeIndexSession(["filler_150"])), settings).select(schemas, "x")
    with_failover = await _selector(FakeManager(FakeIndexSession(["filler_150"])), failover).select(schemas, "x")

    assert len(only) == 127 - 27  # precondition: Anthropic-only selects, down to cap minus headroom
    assert _names(with_failover) == _names(only)


async def test_selection_tiers_budget_and_registry_order(selection_settings: Settings) -> None:
    names = _registry_names()
    ranking = ["filler_150", "make_phone_call", "filler_007", "slack__unknown"] + [
        f"filler_{i:03d}" for i in range(180)
    ]
    session = FakeIndexSession(ranking)

    selected = _names(
        await _selector(FakeManager(session), selection_settings).select(_schemas(names), "Ruf mich an", ["filler_100"])
    )

    assert len(selected) == 127
    assert selected == [n for n in names if n in set(selected)]  # registry order: a stable set is a stable prefix
    assert set(HEAD) | {"filler_100", "filler_150", "filler_007"} <= set(selected)
    assert "slack__unknown" not in selected
    # Everything past the head comes from the ranking: the 180 fillers fill 127 - 10 slots in rank order.
    assert {"filler_179", "filler_178"}.isdisjoint(selected)
    sync_args = next(args for name, args in session.calls if name == "tool_index_sync")
    assert {t["name"] for t in sync_args["tools"]} == set(names)
    search_args = next(args for name, args in session.calls if name == "tool_index_search")
    assert search_args["k"] == 127


async def test_default_list_override_replaces_head(selection_settings: Settings) -> None:
    settings = selection_settings.model_copy(update={"tool_selection_default": ["filler_00*"]})
    # The ranking only names tools past the budget, so everything else comes from the head.
    selector = _selector(FakeManager(FakeIndexSession(["filler_150"]), memory_tools=[]), settings)

    selected = _names(await selector.select(_schemas(_registry_names()), "x"))

    assert [n for n in selected if n.startswith("filler_00")] == [f"filler_00{i}" for i in range(10)]
    assert "filler_150" in selected
    assert "make_phone_call" not in selected


def test_default_list_parses_comma_separated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from pincer.config import Settings

    monkeypatch.setenv("PINCER_TOOL_SELECTION_DEFAULT", "send_file, schedule_*")
    s = Settings(anthropic_api_key="sk-ant-test-key", data_dir=tmp_path)  # type: ignore[arg-type]
    assert s.tool_selection_default == ["send_file", "schedule_*"]


async def test_index_synced_once_per_registry_version(selection_settings: Settings) -> None:
    session = FakeIndexSession(["filler_150"])
    selector = _selector(FakeManager(session), selection_settings)
    schemas = _schemas(_registry_names())

    await selector.select(schemas, "a")
    await selector.select(schemas, "b")
    assert session.count("tool_index_sync") == 1

    await selector.select([*schemas, *_schemas(["new_tool"])], "c")
    assert session.count("tool_index_sync") == 2


async def test_stale_search_resyncs_and_retries(selection_settings: Settings) -> None:
    session = FakeIndexSession(["filler_150"])
    selector = _selector(FakeManager(session), selection_settings)
    schemas = _schemas(_registry_names())
    await selector.select(schemas, "a")

    session.version = ""  # memory server restarted and lost its in-memory index
    selected = _names(await selector.select(schemas, "b"))

    assert session.count("tool_index_sync") == 2
    assert "filler_150" in selected


@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_failure_falls_back_to_head_then_registry_order(
    selection_settings: Settings, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    session = FakeIndexSession(["filler_150"])
    settings = selection_settings
    if failure == "error":
        session.fail = RuntimeError("no such table: tool_index")
    else:
        session.search_delay = 1.0
        settings = selection_settings.model_copy(update={"tool_selection_timeout": 0.05})
    names = _registry_names()

    with caplog.at_level(logging.DEBUG, logger="pincer.tools.selection"):
        selected = _names(await _selector(FakeManager(session), settings).select(_schemas(names), "Ruf mich an"))

    rest = [n for n in names if n not in HEAD][: 127 - len(HEAD)]
    assert set(selected) == set(HEAD) | set(rest)
    fallback = _fallback_logs(caplog)
    assert [r.levelno for r in fallback] == [logging.WARNING]
    assert "filler_179" in fallback[0].getMessage()


async def test_same_cause_is_logged_once_then_at_debug(
    selection_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    session = FakeIndexSession(["filler_150"])
    session.fail = RuntimeError("no such table: tool_index")
    selector = _selector(FakeManager(session), selection_settings)
    schemas = _schemas(_registry_names())

    with caplog.at_level(logging.DEBUG, logger="pincer.tools.selection"):
        for _ in range(3):
            await selector.select(schemas, "x")
        session.fail = None
        await selector.select(schemas, "x")  # recovers
        session.fail = RuntimeError("no such table: tool_index")
        await selector.select(schemas, "x")  # fails again: a new episode, said again

    assert [r.levelno for r in _fallback_logs(caplog)] == [
        logging.WARNING,
        logging.DEBUG,
        logging.DEBUG,
        logging.WARNING,
    ]


async def test_disconnected_server_is_quiet_after_one_warning(
    selection_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """A configured but missing memory server: one warning, no per-turn sync tasks or warnings."""
    session = FakeIndexSession(["filler_150"])
    manager = FakeManager(session)
    manager.connected = False
    selector = _selector(manager, selection_settings)
    schemas = _schemas(_registry_names())
    selector.start_sync(schemas)
    await asyncio.sleep(0)

    with caplog.at_level(logging.INFO, logger="pincer.tools.selection"):
        for _ in range(3):
            selected = _names(await selector.select(schemas, "x"))
        await asyncio.sleep(0)

    assert len(selected) == 127
    assert session.calls == []
    assert selector._sync_task is not None and selector._sync_task.done()  # no new task per turn
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "not connected" in warnings[0]


async def test_ranking_starts_once_server_connects(selection_settings: Settings) -> None:
    """Whether the index is available is checked per turn, not fixed at startup."""
    session = FakeIndexSession(["filler_150"])
    manager = FakeManager(session)
    manager.connected = False
    selector = _selector(manager, selection_settings)
    schemas = _schemas(_registry_names())

    first = _names(await selector.select(schemas, "x"))
    manager.connected = True
    second = _names(await selector.select(schemas, "x"))

    assert "filler_150" not in first
    assert "filler_150" in second


async def test_old_server_names_dropped_tools_once_at_info(
    selection_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """An older memory server image (no tool_index_*): no index calls, no warnings, one info line."""
    session = FakeIndexSession(["filler_150"], has_index=False)
    selector = _selector(FakeManager(session), selection_settings)
    schemas = _schemas(_registry_names())
    selector.start_sync(schemas)

    with caplog.at_level(logging.INFO, logger="pincer.tools.selection"):
        await asyncio.sleep(0)
        selected = _names(await selector.select(schemas, "x"))
        await selector.select(schemas, "y")

    assert len(selected) == 127
    assert "make_phone_call" in selected
    assert session.calls == []
    assert [r.levelno for r in caplog.records] == [logging.INFO]
    assert "older image" in caplog.records[0].getMessage()
    assert "filler_179" in caplog.records[0].getMessage()


async def test_sync_still_running_falls_back_without_waiting(
    selection_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """A long first build (model download) must not hold each turn up to the timeout."""
    session = FakeIndexSession(["filler_150"])
    session.sync_gate = asyncio.Event()
    selector = _selector(FakeManager(session), selection_settings)
    schemas = _schemas(_registry_names())
    selector.start_sync(schemas)
    await asyncio.sleep(0)

    with caplog.at_level(logging.INFO, logger="pincer.tools.selection"):
        loop = asyncio.get_running_loop()
        started = loop.time()
        first = _names(await selector.select(schemas, "x"))
        assert loop.time() - started < 0.5  # well under the 3 s timeout

    assert "filler_150" not in first
    assert "still being built" in _fallback_logs(caplog)[0].getMessage()

    session.sync_gate.set()
    await asyncio.sleep(0)
    second = _names(await selector.select(schemas, "x"))
    assert "filler_150" in second
    assert session.count("tool_index_sync") == 1


async def test_empty_query_skips_ranking_quietly(
    selection_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    session = FakeIndexSession(["filler_150"])
    with caplog.at_level(logging.INFO, logger="pincer.tools.selection"):
        selected = await _selector(FakeManager(session), selection_settings).select(_schemas(_registry_names()), "  ")
    assert len(selected) == 127
    assert session.count("tool_index_search") == 0
    assert not caplog.records


async def test_background_sync_failure_warns_once_per_cause(
    selection_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    session = FakeIndexSession(["filler_150"])
    session.fail = RuntimeError("Dimension mismatch for inserted vector")
    selector = _selector(FakeManager(session), selection_settings)
    schemas = _schemas(_registry_names())

    with caplog.at_level(logging.WARNING, logger="pincer.tools.selection"):
        for _ in range(2):
            selector.start_sync(schemas)
            await asyncio.sleep(0)

    sync_warnings = [r.getMessage() for r in caplog.records if "sync" in r.getMessage()]
    assert len(sync_warnings) == 1
    assert "Dimension mismatch" in sync_warnings[0]


def test_env_example_lists_the_default_tools(settings: Settings) -> None:
    """.env.example documents exactly the built-in tool_selection_default."""
    env_example = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    line = next(x for x in env_example.splitlines() if x.startswith("# PINCER_TOOL_SELECTION_DEFAULT="))
    assert line.split("=", 1)[1].split(",") == settings.tool_selection_default


@pytest.mark.parametrize(
    ("enabled", "fallback", "builds"),
    [
        (True, [], False),  # Anthropic only: no memory server to rank on, so nothing to trim by
        (True, ["openai"], True),  # an OpenAI-wire provider is reachable: the 128-tool limit can bite
        (False, ["openai"], False),
        (False, [], False),
    ],
    ids=["anthropic-only", "openai-fallback", "disabled-openai-fallback", "disabled-anthropic-only"],
)
async def test_serve_agent_gets_a_selector_without_mcp_only_when_an_openai_wire_provider_is_reachable(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, enabled: bool, fallback: list[str], builds: bool
) -> None:
    """`pincer serve` builds its own agent (no MCP, so no ranking): it keeps the default and recent tools
    first when it outgrows the cap for an OpenAI-wire provider, and sends every tool otherwise."""
    from unittest.mock import MagicMock

    from pincer.api import _deps

    settings = settings.model_copy(update={"tool_selection_enabled": enabled, "fallback_providers": fallback})
    monkeypatch.setattr("pincer.config.get_settings_relaxed", lambda: settings)
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock())

    agent = await _deps.build_agent_from_settings()
    try:
        assert isinstance(agent.tool_selector, ToolSelector) is builds
        if builds:
            assert agent.tool_selector._mcp_manager is None
    finally:
        await agent._sessions.close()
        await agent._costs.close()


def test_headroom_must_leave_room_below_the_tool_cap() -> None:
    from pydantic import ValidationError

    from pincer.config.tools import ToolSettings

    defaults = ToolSettings()
    assert (defaults.tool_selection_max, defaults.tool_selection_headroom) == (50, 15)
    assert ToolSettings(tool_selection_headroom=0).tool_selection_headroom == 0
    with pytest.raises(
        ValidationError, match=r"tool_selection_headroom \(50\) must be below tool_selection_max \(50\)"
    ):
        ToolSettings(tool_selection_headroom=50)  # an explicit headroom at the new default cap fails at startup
    with pytest.raises(
        ValidationError, match=r"tool_selection_headroom \(60\) must be below tool_selection_max \(60\)"
    ):
        ToolSettings(tool_selection_max=60, tool_selection_headroom=60)
    with pytest.raises(ValidationError, match="greater than or equal to 0"):
        ToolSettings(tool_selection_headroom=-1)


def test_the_headroom_error_names_the_fix() -> None:
    """A deployment that set only the headroom for the old cap of 127 meets this on upgrade: the message says
    which two settings to change, with the environment names."""
    from pydantic import ValidationError

    from pincer.config.tools import ToolSettings

    with pytest.raises(ValidationError) as raised:
        ToolSettings(tool_selection_headroom=60)

    assert (
        "tool_selection_headroom (60) must be below tool_selection_max (50): "
        "raise PINCER_TOOL_SELECTION_MAX (at most 127) or lower PINCER_TOOL_SELECTION_HEADROOM"
    ) in str(raised.value)


def test_the_cap_cannot_be_set_above_127() -> None:
    """OpenAI rejects more than 128 tools, and the cap is one number for every wire."""
    from pydantic import ValidationError

    from pincer.config.tools import ToolSettings

    assert ToolSettings(tool_selection_max=127).tool_selection_max == 127
    with pytest.raises(ValidationError, match="less than or equal to 127"):
        ToolSettings(tool_selection_max=128)


def test_env_example_lists_the_default_cap_and_headroom() -> None:
    from pincer.config.tools import ToolSettings

    env_example = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    defaults = ToolSettings()
    assert f"# PINCER_TOOL_SELECTION_MAX={defaults.tool_selection_max}" in env_example.splitlines()
    assert f"# PINCER_TOOL_SELECTION_HEADROOM={defaults.tool_selection_headroom}" in env_example.splitlines()


async def test_a_fresh_selection_leaves_the_headroom_free(selection_settings: Settings) -> None:
    ranking = [f"filler_{i:03d}" for i in range(180)]
    settings = selection_settings.model_copy(update={"tool_selection_headroom": 27})
    selector = _selector(FakeManager(FakeIndexSession(ranking)), settings)

    selected = _names(await selector.select(_schemas(_registry_names()), "hello"))

    assert len(selected) == 127 - 27
    assert set(HEAD) <= set(selected)


async def test_a_kept_tool_no_longer_registered_leaves_the_list(selection_settings: Settings) -> None:
    """An MCP server that went away takes its tools out; the rest keep their order, new tools follow."""
    settings = selection_settings.model_copy(update={"tool_selection_headroom": 27})
    selector = _selector(FakeManager(FakeIndexSession(["filler_150", "filler_005"])), settings)
    kept = ["filler_005", "slack__gone", "filler_001"]

    selected = _names(await selector.select(_schemas(_registry_names()), "hello", kept=kept))

    assert selected == ["filler_005", "filler_001", *HEAD, "filler_150"]


# ── What a turn sends ────────────────────────────────────────────────────────

REGISTRY = [f"t{i}" for i in range(12)]


@pytest.fixture
def capped(settings: Settings) -> Settings:
    """Anthropic only, seven tools at most, three of them kept free: a fresh selection sends four."""
    return settings.model_copy(
        update={"tool_selection_max": 7, "tool_selection_headroom": 3, "tool_selection_default": []}
    )


async def test_an_append_keeps_the_list_and_puts_the_new_tool_at_its_end(capped: Settings) -> None:
    selector = _selector(FakeManager(FakeIndexSession(["t9", "t5"]), memory_tools=[]), capped)
    kept = ["t0", "t1", "t5", "t9"]

    selection = await selector.select(_schemas(REGISTRY), "hello", kept=kept)

    assert _names(selection) == kept  # everything ranked is already in the list
    selector = _selector(FakeManager(FakeIndexSession(["t9", "t7"]), memory_tools=[]), capped)

    selection = await selector.select(_schemas(REGISTRY), "hello", kept=kept)

    assert _names(selection) == [*kept, "t7"]


async def test_a_full_list_that_cannot_take_a_ranked_tool_is_selected_afresh(capped: Settings) -> None:
    selector = _selector(FakeManager(FakeIndexSession(["t9", "t10", "t11"]), memory_tools=[]), capped)
    kept = ["t0", "t1", "t2", "t3", "t4", "t5", "t6"]  # seven kept: not one of the three ranked tools fits

    selection = await selector.select(_schemas(REGISTRY), "hello", kept=kept)

    assert _names(selection) == ["t0", "t9", "t10", "t11"]  # t1-t6 are dropped


async def test_an_append_takes_as_many_ranked_tools_as_fit(capped: Settings) -> None:
    selector = _selector(FakeManager(FakeIndexSession(["t9", "t10", "t11"]), memory_tools=[]), capped)
    kept = ["t0", "t1", "t2", "t3", "t4"]  # five kept of seven: two of the three ranked tools fit

    selection = await selector.select(_schemas(REGISTRY), "hello", kept=kept)

    assert _names(selection) == [*kept, "t9", "t10"]


async def test_kept_tools_that_are_gone_are_not_kept(capped: Settings) -> None:
    selector = _selector(FakeManager(FakeIndexSession(["t9"]), memory_tools=[]), capped)

    selection = await selector.select(_schemas(REGISTRY), "hello", kept=["t3", "slack__gone"])

    assert _names(selection) == ["t3", "t9"]
    fresh = await selector.select(_schemas(REGISTRY), "hello", kept=["slack__gone"])  # nothing left: fresh
    assert "slack__gone" not in _names(fresh)


# ── The head: default, memory and recent tools ───────────────────────────────

REGISTRY_20 = [f"t{i}" for i in range(20)]


@pytest.fixture
def head_settings(settings: Settings) -> Settings:
    """Ten tools at most, four of them kept free: a fresh list fills six."""
    return settings.model_copy(update={"tool_selection_max": 10, "tool_selection_headroom": 4})


def _head_logs(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("Default, memory and recent tools")]


def _head_selector(
    settings: Settings,
    default: list[str],
    memory: list[str] | None = None,
    ranking: list[str] | None = None,
) -> ToolSelector:
    settings = settings.model_copy(update={"tool_selection_default": default})
    return _selector(FakeManager(FakeIndexSession(ranking or ["t0", "t1"]), memory_tools=memory or []), settings)


async def test_a_head_past_the_fresh_fill_is_sent_whole_with_one_warning(
    head_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """Eight head tools against a fill of six: all eight go out (never above the cap of ten), the two slots left
    go to the best ranked matches, and the operator is told once what to change."""
    selector = _head_selector(head_settings, [f"t{i}" for i in range(10, 18)])

    with caplog.at_level(logging.DEBUG, logger="pincer.tools.selection"):
        first = await selector.select(_schemas(REGISTRY_20), "hello")
        second = await selector.select(_schemas(REGISTRY_20), "hello again")

    assert _names(first) == ["t0", "t1", *(f"t{i}" for i in range(10, 18))]  # the head and the two ranked matches
    assert _names(second) == _names(first)
    logs = _head_logs(caplog)
    assert [r.levelno for r in logs] == [logging.WARNING, logging.DEBUG]
    message = logs[0].getMessage()
    for fact in ("(8)", "tool_selection_max 10", "tool_selection_headroom 4", "2 free", "raise tool_selection_max"):
        assert fact in message
    assert "dropping" not in message


async def test_a_head_past_the_fresh_fill_leaves_its_free_slots_to_the_top_ranked_matches(
    head_settings: Settings,
) -> None:
    """Eight head tools against a fill of six and a cap of ten: the two free slots take the two best matches."""
    selector = _head_selector(head_settings, _t(10, 11, 12, 13, 14, 15, 16, 17), ranking=_t(2, 1, 0))

    selection = await selector.select(_schemas(REGISTRY_20), "hello")

    assert _names(selection) == [*_t(1, 2), *_t(10, 11, 12, 13, 14, 15, 16, 17)]  # t0, the third, does not fit


def _t(*numbers: int) -> list[str]:
    return [f"t{n}" for n in numbers]


@pytest.mark.parametrize(
    ("default", "memory", "recent", "dropped"),
    [
        (_t(10, 11, 12, 13, 14, 15), _t(16, 17, 18), _t(1, 2, 3), _t(2, 3)),  # recent tools go first
        (_t(8, 9, 10, 11, 12, 13, 14, 15), _t(16, 17, 18, 19), [], _t(18, 19)),  # then memory tools, from the tail
        (_t(8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19), [], [], _t(18, 19)),  # default tools last
    ],
    ids=["recent-first", "then-memory", "defaults-last"],
)
async def test_a_head_past_the_cap_is_cut_from_the_tail_and_the_warning_names_what_went(
    head_settings: Settings,
    caplog: pytest.LogCaptureFixture,
    default: list[str],
    memory: list[str],
    recent: list[str],
    dropped: list[str],
) -> None:
    selector = _head_selector(head_settings, default, memory)
    head = [*default, *memory, *recent]

    with caplog.at_level(logging.DEBUG, logger="pincer.tools.selection"):
        selection = await selector.select(_schemas(REGISTRY_20), "hello", recent)

    assert len(head) == 12  # precondition: two more than the cap
    assert _names(selection) == sorted(head[:10], key=REGISTRY_20.index)  # the cap, registry order
    [log] = _head_logs(caplog)
    assert log.levelno == logging.WARNING
    assert log.getMessage().endswith(
        f"dropping: {', '.join(dropped)}; raise tool_selection_max or shorten tool_selection_default"
    )
    assert "(12)" in log.getMessage()


async def test_the_cut_head_warns_again_only_when_what_is_dropped_changes_to_a_set_not_said_before(
    head_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    settings = head_settings.model_copy(update={"tool_selection_default": _t(10, 11, 12, 13, 14, 15)})
    manager = FakeManager(FakeIndexSession(["t0"]), memory_tools=_t(16, 17, 18))
    selector = _selector(manager, settings)
    schemas = _schemas(REGISTRY_20)
    # (memory tools, recent tools, what the turn says about dropping)
    turns: list[tuple[list[str], list[str], int | None]] = [
        (_t(16, 17, 18), _t(1, 2, 3), logging.WARNING),  # drops t2, t3
        (_t(16, 17, 18), _t(1, 2, 3), logging.DEBUG),  # the same set
        (_t(16, 17, 18), _t(1, 2, 4), logging.WARNING),  # drops t2, t4: a different set
        (_t(16, 17, 18), _t(1, 2, 4), logging.DEBUG),
        ([], [], None),  # six head tools: the fresh fill, nothing to say
        (_t(16, 17, 18), _t(1, 2, 4), logging.DEBUG),  # a set said before stays quiet, even after the head fit again
    ]

    seen: list[int | None] = []
    with caplog.at_level(logging.DEBUG, logger="pincer.tools.selection"):
        for memory, recent, _ in turns:
            manager.memory_tools = memory
            before = len(_head_logs(caplog))
            await selector.select(schemas, "hello", recent)
            new = _head_logs(caplog)[before:]
            seen.append(new[0].levelno if new else None)

    assert seen == [level for *_, level in turns]


async def test_conversations_that_drop_different_head_tools_warn_once_each_not_on_every_turn(
    head_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    settings = head_settings.model_copy(update={"tool_selection_default": _t(10, 11, 12, 13, 14, 15)})
    manager = FakeManager(FakeIndexSession(["t0"]), memory_tools=_t(16, 17, 18))
    selector = _selector(manager, settings)  # one selector serves every conversation
    schemas = _schemas(REGISTRY_20)
    first, second = _t(1, 2, 3), _t(1, 2, 4)  # the recent tools of two conversations: they drop t2, t3 and t2, t4

    seen: list[int | None] = []
    with caplog.at_level(logging.DEBUG, logger="pincer.tools.selection"):
        for recent in (first, second, first, second):
            before = len(_head_logs(caplog))
            await selector.select(schemas, "hello", recent)
            new = _head_logs(caplog)[before:]
            seen.append(new[0].levelno if new else None)

    assert seen == [logging.WARNING, logging.WARNING, logging.DEBUG, logging.DEBUG]


async def test_a_head_under_the_fresh_fill_is_topped_up_with_ranked_matches_and_says_nothing(
    head_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    selector = _head_selector(head_settings, _t(10, 11), ranking=_t(15, 16, 17, 18))

    with caplog.at_level(logging.DEBUG, logger="pincer.tools.selection"):
        selection = await selector.select(_schemas(REGISTRY_20), "hello")

    assert _names(selection) == _t(10, 11, 15, 16, 17, 18)  # the head, then ranked, to the fill of six
    assert _head_logs(caplog) == []


async def test_a_head_exactly_the_fresh_fill_leaves_the_headroom_free_and_says_nothing(
    head_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    selector = _head_selector(head_settings, _t(10, 11, 12, 13, 14, 15), ranking=_t(1, 2))

    with caplog.at_level(logging.DEBUG, logger="pincer.tools.selection"):
        selection = await selector.select(_schemas(REGISTRY_20), "hello")

    assert _names(selection) == _t(10, 11, 12, 13, 14, 15)  # no ranked match fits
    assert _head_logs(caplog) == []


async def test_a_list_whose_head_leaves_two_ranked_slots_is_kept_while_those_two_are_in_it(
    head_settings: Settings,
) -> None:
    """Head 8 of a cap of 10: only the top two ranked tools can ever be in the list. Ranks 3-4 (inside the
    headroom of 4) are not, and must not make the list be selected afresh turn after turn: the kept order
    (a cached prefix, not registry order) survives."""
    head = _t(10, 11, 12, 13, 14, 15, 16, 17)
    selector = _head_selector(head_settings, head, ranking=_t(1, 0, 2, 3, 4))
    kept = [*_t(1, 0), *head]  # not registry order: a fresh selection would put t0 first

    selection = await selector.select(_schemas(REGISTRY_20), "hello", kept=kept)

    assert _names(selection) == kept


async def test_a_list_whose_head_leaves_two_ranked_slots_takes_a_new_top_match_that_fits(
    head_settings: Settings,
) -> None:
    head = _t(10, 11, 12, 13, 14, 15, 16, 17)
    selector = _head_selector(head_settings, head, ranking=_t(1, 0, 2, 3))
    kept = [*head, "t1"]  # one slot left: t0, the second match, fits

    selection = await selector.select(_schemas(REGISTRY_20), "hello", kept=kept)

    assert _names(selection) == [*kept, "t0"]


async def test_a_full_list_whose_top_matches_gained_a_tool_is_selected_afresh(head_settings: Settings) -> None:
    head = _t(10, 11, 12, 13, 14, 15, 16, 17)
    selector = _head_selector(head_settings, head, ranking=_t(2, 0, 1))
    kept = [*head, *_t(1, 0)]  # full: t2, the new best match, does not fit

    selection = await selector.select(_schemas(REGISTRY_20), "hello", kept=kept)

    assert _names(selection) == [*_t(0, 2), *head]  # t1 is dropped, registry order


async def test_a_head_exactly_the_cap_is_sent_whole_with_the_over_fill_warning(
    head_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    selector = _head_selector(head_settings, _t(10, 11, 12, 13, 14, 15, 16, 17, 18, 19), ranking=_t(1, 2))

    with caplog.at_level(logging.DEBUG, logger="pincer.tools.selection"):
        selection = await selector.select(_schemas(REGISTRY_20), "hello")

    assert _names(selection) == _t(10, 11, 12, 13, 14, 15, 16, 17, 18, 19)
    [log] = _head_logs(caplog)
    assert log.levelno == logging.WARNING
    assert "(10)" in log.getMessage()
    assert "0 free" in log.getMessage()
    assert "dropping" not in log.getMessage()


# ── The core: what deferred mode declares normally (initiative sdk-upgrade-deferred-tools, slice 7) ──


def test_the_core_is_the_default_tools_then_the_memory_servers_registered_tools(head_settings: Settings) -> None:
    selector = _head_selector(head_settings, ["t12", "t1*"], memory=["t3", "t7", "gone__tool"])

    core = selector.core(_schemas(REGISTRY_20))

    # patterns in the order of the default list, each in registry order; then the server's tools that exist
    assert core == ["t12", "t1", "t10", "t11", "t13", "t14", "t15", "t16", "t17", "t18", "t19", "t3", "t7"]


def test_the_core_is_whole_where_the_head_is_cut_at_the_cap(head_settings: Settings) -> None:
    """The head is cut to the cap (ten); every core tool is declared whatever the cap says."""
    default = _t(10, 11, 12, 13, 14, 15, 16, 17, 18, 19)
    selector = _head_selector(head_settings, default, memory=["t3", "t4"])

    assert selector.core(_schemas(REGISTRY_20)) == [*default, "t3", "t4"]
    # the cut keeps the ten defaults and drops the memory tools, its tail
    assert selector._fit_head(selector._head_units(_schemas(REGISTRY_20), [])) == default


def test_the_core_keeps_the_memory_tools_while_the_server_is_down(head_settings: Settings) -> None:
    """They stay registered until a reconnect replaces them: dropping them from the core would change the declared
    tools twice per outage and write the prompt cache each time."""
    manager = FakeManager(FakeIndexSession(), memory_tools=["t3", "t7"])
    selector = _selector(manager, head_settings.model_copy(update={"tool_selection_default": ["t12"]}))
    schemas = _schemas(REGISTRY_20)
    up = selector.core(schemas)

    manager.connected = False

    assert selector.core(schemas) == up == ["t12", "t3", "t7"]


def test_a_tool_called_in_the_conversation_is_not_core(head_settings: Settings) -> None:
    selector = _head_selector(head_settings, ["t10"], memory=["t3"])
    schemas = _schemas(REGISTRY_20)

    assert selector._head(schemas, ["t5", "t10"]) == ["t10", "t3", "t5"]  # recent tools are in the head
    assert selector.core(schemas) == ["t10", "t3"]  # and out of the core: they are surfaced when first picked


def test_the_core_does_not_depend_on_the_turn_without_a_memory_server(head_settings: Settings) -> None:
    selector = _selector(None, head_settings.model_copy(update={"tool_selection_default": ["t10"]}))

    assert selector.core(_schemas(REGISTRY_20)) == ["t10"]


# ── Companions and find_tools (issue #490) ────────────────────────────────────

DOC_COMPANIONS = {"google__create_doc": ("google__get_doc_content", "google__search_drive_files")}


def _doc_registry() -> list[str]:
    """The registry with create_doc early and its companions registered last, far past any fill."""
    names = _registry_names()
    return names[:50] + ["google__create_doc"] + names[50:] + ["google__get_doc_content", "google__search_drive_files"]


def _companion_selector(manager: FakeManager | None, settings: Settings) -> ToolSelector:
    return ToolSelector(cast("MCPClientManager | None", manager), settings, companions=lambda: DOC_COMPANIONS)


async def test_a_ranked_tool_brings_its_companions(selection_settings: Settings) -> None:
    """Ranking picks create_doc alone; the tools that read and find an existing doc come with it."""
    selector = _companion_selector(FakeManager(FakeIndexSession(["google__create_doc"])), selection_settings)
    names = _names(await selector.select(_schemas(_doc_registry()), "continue that document"))
    assert {"google__create_doc", "google__get_doc_content", "google__search_drive_files"} <= set(names)


async def test_a_recent_tool_brings_its_companions(selection_settings: Settings) -> None:
    """A conversation that created a doc gets the tools to read it on its next turn, whatever ranks."""
    selector = _companion_selector(FakeManager(FakeIndexSession(["filler_000"])), selection_settings)
    names = _names(
        await selector.select(_schemas(_doc_registry()), "and now?", recent_tool_names=["google__create_doc"])
    )
    assert {"google__get_doc_content", "google__search_drive_files"} <= set(names)


async def test_a_kept_list_appends_the_companions_of_a_ranked_tool(settings: Settings) -> None:
    """A conversation's list grows by the ranked tool and its companions, after the tools already sent."""
    selector = _companion_selector(FakeManager(FakeIndexSession(["google__create_doc"])), settings)
    schemas = _schemas(_doc_registry())
    kept = ["filler_000", "filler_001"]
    names = _names(await selector.select(schemas, "continue that document", kept=kept))
    assert names[:2] == kept
    assert {"google__create_doc", "google__get_doc_content", "google__search_drive_files"} <= set(names[2:])


async def test_without_ranking_a_tool_in_the_fill_brings_its_companions_past_the_cut(
    selection_settings: Settings,
) -> None:
    selector = _companion_selector(None, selection_settings)  # no memory server: registry order
    schemas = _schemas(_doc_registry())
    names = _names(await selector.select(schemas, "continue that document"))
    assert len(names) == selection_settings.tool_selection_max
    assert {"google__create_doc", "google__get_doc_content", "google__search_drive_files"} <= set(names)


async def test_companions_that_are_not_registered_are_skipped(selection_settings: Settings) -> None:
    selector = _companion_selector(FakeManager(FakeIndexSession(["google__create_doc"])), selection_settings)
    names = _names(await selector.select(_schemas([*_registry_names(), "google__create_doc"]), "a doc"))
    assert "google__create_doc" in names
    assert "google__get_doc_content" not in names


async def test_search_returns_the_best_matches_with_their_companions(selection_settings: Settings) -> None:
    session = FakeIndexSession(["google__create_doc", "filler_003"])
    selector = _companion_selector(FakeManager(session), selection_settings)
    assert await selector.search(_schemas(_doc_registry()), "a doc") == [
        "google__create_doc",
        "google__get_doc_content",
        "google__search_drive_files",
        "filler_003",
    ]
    assert [args["k"] for name, args in session.calls if name == "tool_index_search"] == [10]


async def test_search_says_why_it_cannot_rank(selection_settings: Settings) -> None:
    with pytest.raises(RuntimeError, match="no memory MCP server"):
        await _companion_selector(None, selection_settings).search(_schemas(_doc_registry()), "a doc")
    manager = FakeManager(FakeIndexSession())
    manager.connected = False
    with pytest.raises(RuntimeError, match="not connected"):
        await _companion_selector(manager, selection_settings).search(_schemas(_doc_registry()), "a doc")


def _find_tools_registry(names: list[str], selector: ToolSelector) -> Any:
    from pincer.tools.builtin.find_tools import register_find_tools
    from pincer.tools.registry import ToolRegistry

    registry = ToolRegistry()

    async def noop() -> str:
        return "ok"

    for name in names:
        registry.register(name=name, description=name, handler=noop, parameters={"type": "object", "properties": {}})
    register_find_tools(registry, selector)
    return registry


async def test_find_tools_reports_the_matches_in_the_format_the_agent_reads(selection_settings: Settings) -> None:
    from pincer.tools.builtin.find_tools import found_tools

    session = FakeIndexSession(["find_tools", "google__create_doc"])
    selector = _companion_selector(FakeManager(session), selection_settings)
    registry = _find_tools_registry(_doc_registry(), selector)

    result = await registry.get("find_tools").handler(query="read an existing Google Doc")

    assert found_tools(result) == ["google__create_doc", "google__get_doc_content", "google__search_drive_files"]
    assert "find_tools" not in found_tools(result)  # never reports itself


async def test_find_tools_without_ranking_raises_a_tool_error(selection_settings: Settings) -> None:
    """A failed search is a tool error (is_error), so repeated failures count toward the agent's error stop."""
    from pincer.exceptions import ToolReportedError

    registry = _find_tools_registry(_doc_registry(), _companion_selector(None, selection_settings))
    with pytest.raises(ToolReportedError, match="tool search is unavailable right now \\(no memory MCP server"):
        await registry.get("find_tools").handler(query="read a doc")


async def test_find_tools_when_every_tool_is_sent_says_so(selection_settings: Settings) -> None:
    from pincer.tools.builtin.find_tools import found_tools

    session = FakeIndexSession(["filler_000"])
    registry = _find_tools_registry(["filler_000", "filler_001"], _selector(FakeManager(session), selection_settings))
    result = await registry.get("find_tools").handler(query="anything")
    assert result.startswith("Every tool is already available")
    assert found_tools(result) == []
    assert session.calls == []


def test_found_tools_reads_only_its_own_format() -> None:
    from pincer.tools.builtin.find_tools import found_tools

    assert found_tools("- google__create_doc") == []
    assert found_tools("No tool matches that request.") == []


def test_find_tools_is_core_whatever_the_default_list(selection_settings: Settings) -> None:
    """A deployment that sets its own PINCER_TOOL_SELECTION_DEFAULT still sends find_tools, declared normally
    in deferred mode (it is core)."""
    custom = selection_settings.model_copy(update={"tool_selection_default": ["send_file"]})
    selector = _selector(FakeManager(FakeIndexSession()), custom)
    schemas = _schemas([*_registry_names(), "find_tools"])
    assert "find_tools" in selector.core(schemas)
    assert "find_tools" not in selector.core(_schemas(_registry_names()))  # only once registered


async def test_a_ranked_tool_at_the_end_of_the_slots_keeps_its_companions(settings: Settings) -> None:
    """A conversation's list appends the top `headroom` ranked tools; one at the edge of that slice is sent
    whole with its companions, or not at all, never alone (issue #490 review)."""
    headroom = settings.model_copy(update={"tool_selection_max": 127, "tool_selection_headroom": 3})
    ranking = ["filler_010", "filler_011", "google__create_doc"]  # create_doc is the third, the last slot
    selector = _companion_selector(FakeManager(FakeIndexSession(ranking)), headroom)
    names = _names(await selector.select(_schemas(_doc_registry()), "a doc", kept=["filler_000"]))
    assert {"google__create_doc", "google__get_doc_content", "google__search_drive_files"} <= set(names)


async def test_a_kept_list_without_room_for_a_whole_unit_does_not_send_the_tool_alone(settings: Settings) -> None:
    """One slot left: create_doc and its two companions do not fit, so it is not appended alone; the list is
    selected afresh instead, with the unit whole."""
    tight = settings.model_copy(update={"tool_selection_max": 127, "tool_selection_headroom": 27})
    selector = _companion_selector(FakeManager(FakeIndexSession(["google__create_doc"])), tight)
    schemas = _schemas(_doc_registry())
    kept = [n for n in _names(schemas) if not n.startswith("google__")][:126]
    names = _names(await selector.select(schemas, "a doc", kept=kept))
    assert "google__create_doc" in names
    assert {"google__get_doc_content", "google__search_drive_files"} <= set(names)


async def test_without_ranking_the_cut_never_splits_a_tool_from_its_companions(selection_settings: Settings) -> None:
    """In registry order the fill can end right after a Docs tool: the tool is then left out, not sent alone."""
    fill = selection_settings.tool_selection_max - selection_settings.tool_selection_headroom
    filler = [f"filler_{i:03d}" for i in range(fill - 1)]  # create_doc takes the fill's last slot
    names = [*filler, "google__create_doc", "google__get_doc_content", "google__search_drive_files", "x", "y"]
    selector = _companion_selector(None, selection_settings)
    chosen = set(_names(await selector.select(_schemas(names), "a doc")))
    assert "google__create_doc" not in chosen  # its unit does not fit whole in the last slot
    assert "google__get_doc_content" in chosen  # the slot goes to the next unit that fits (it has no companions)
    assert len(chosen) == fill


def test_companions_given_twice_are_merged() -> None:
    from pincer.tools.registry import ToolRegistry

    registry = ToolRegistry()
    registry.add_companions(["a"], ["b", "c"])
    registry.add_companions(["a", "d"], ["c", "e"])
    assert registry.companions() == {"a": ("b", "c", "e"), "d": ("c", "e")}


def _capped(settings: Settings, default: list[str]) -> Settings:
    return settings.model_copy(
        update={"tool_selection_max": 10, "tool_selection_headroom": 0, "tool_selection_default": default}
    )


async def test_a_head_cut_at_the_cap_never_keeps_a_tool_without_its_companions(settings: Settings) -> None:
    """PR #491 review: eight defaults and a recent create_doc (with two companions) pass a cap of ten; the unit
    is dropped whole rather than sent with part of its companions."""
    capped = _capped(settings, [f"filler_{i:03d}" for i in range(8)])
    selector = _companion_selector(None, capped)
    names = set(_names(await selector.select(_schemas(_doc_registry()), "", recent_tool_names=["google__create_doc"])))
    assert ("google__create_doc" in names) == ({"google__get_doc_content", "google__search_drive_files"} <= names)
    assert "google__create_doc" not in names
    assert len(names) <= 10


async def test_find_tools_survives_a_default_list_that_fills_the_cap(settings: Settings) -> None:
    """PR #491 review: a default pattern matching more than the cap still leaves find_tools in the turn's tools."""
    capped = _capped(settings, ["filler_*"])
    selector = _companion_selector(None, capped)
    names = _names(await selector.select(_schemas([*_registry_names(), "find_tools"]), "hello"))
    assert "find_tools" in names
    assert len(names) == 10


async def test_a_saved_list_without_companions_is_repaired(settings: Settings) -> None:
    """PR #491 review: a list saved before create_doc had companions gets them appended, after its prefix, even
    when create_doc is neither recent nor ranked this turn."""
    selector = _companion_selector(FakeManager(FakeIndexSession(["filler_001"])), settings)
    kept = ["filler_000", "google__create_doc"]
    names = _names(await selector.select(_schemas(_doc_registry()), "something else", kept=kept))
    assert names[:2] == kept
    assert {"google__get_doc_content", "google__search_drive_files"} <= set(names[2:])
