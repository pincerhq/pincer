"""
Pincer's MCP server after the builtin calendar module is gone (slice E).

External clients keep ``pincer_calendar_today``: an MCP-only alias that lists
today's events through the Workspace list tool (it is never put back into the
model's registry). Default exposed tools and the scope map name the Workspace
calendar tools, and an exported name that is not registered logs a warning.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import logging
import pathlib
import tomllib
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from mcp.server.mcpserver import MCPServer
from mcp_fakes import served_text

from integrations.google.fake_calendar import FakeCalendarFactory, FakeCalendarService
from pincer.integrations.google.calendar_render import EDIT_HINT, EDIT_HINT_KEY
from pincer.integrations.google.tools_calendar import google__list_events, register_calendar_tools
from pincer.mcp.auth.scopes import check_tool_scope
from pincer.mcp.calendar_alias import MCP_TOOL_CONTEXT, NOT_CONNECTED
from pincer.mcp.config import MCPServerExportConfig, _parse_mcp_config
from pincer.mcp.embedded import EmbeddedMCPShell
from pincer.mcp.exporter import PincerToolExporter
from pincer.tools.registry import ToolRegistry

KYIV = ZoneInfo("Europe/Kyiv")
BERLIN = ZoneInfo("Europe/Berlin")
SRC = pathlib.Path(__file__).resolve().parents[3] / "src"


@pytest.fixture
def fake() -> FakeCalendarService:
    return FakeCalendarService({"primary": "Europe/Kyiv"})


@pytest.fixture
def registry(fake, google_token) -> ToolRegistry:
    reg = ToolRegistry()
    register_calendar_tools(reg, FakeCalendarFactory(fake))
    return reg


def _seed_today(fake: FakeCalendarService) -> None:
    """One event at noon today in the calendar's zone (Kyiv) and one tomorrow."""
    today = datetime.now(KYIV).date()
    noon = datetime.combine(today, datetime.min.time(), KYIV).replace(hour=12)
    fake.seed_event("primary", "Lunch with Ana", noon.isoformat(), (noon + timedelta(hours=1)).isoformat())
    tomorrow = noon + timedelta(days=1)
    fake.seed_event("primary", "Tomorrow's call", tomorrow.isoformat(), (tomorrow + timedelta(hours=1)).isoformat())


def _exported(registry: ToolRegistry, expose_tools: list[str]) -> MCPServer:
    """A real MCPServer with *expose_tools* exported from *registry*."""
    server = MCPServer("test")
    PincerToolExporter(registry, expose_tools=expose_tools).export_to(server)
    return server


async def _call(server: MCPServer, name: str, **arguments: object) -> str:
    """Call *name* the way an MCP client does; returns the served text."""
    return served_text(await server.call_tool(name, arguments))


def _agent(registry: ToolRegistry) -> MagicMock:
    agent = MagicMock()
    agent._ask_user_callback = None
    agent._ask_user_on_active_channel = AsyncMock(return_value="ok")
    agent._audit_log = None
    agent.tool_registry = registry
    return agent


async def test_exporter_keeps_pincer_calendar_today_by_default(registry, fake) -> None:
    _seed_today(fake)
    server = _exported(registry, MCPServerExportConfig().expose_tools)

    assert "pincer_calendar_today" in {t.name for t in await server.list_tools()}
    text = await _call(server, "pincer_calendar_today")
    assert "Lunch with Ana" in text
    assert "Tomorrow's call" not in text
    assert "calendar_today" not in registry.list_tools()  # MCP-only, never offered to the model


async def test_alias_day_is_the_calendar_zone_day_not_the_clock_day(registry, fake, monkeypatch) -> None:
    """23:30 Berlin (the clock) is already 00:30 the next day in Kyiv (the calendar)."""
    late_berlin = datetime(2026, 11, 12, 23, 30, tzinfo=BERLIN)
    monkeypatch.setattr("pincer.mcp.calendar_alias._now", lambda: late_berlin)
    kyiv_13th = datetime(2026, 11, 13, 9, 0, tzinfo=KYIV)
    fake.seed_event("primary", "Kyiv 13th", kyiv_13th.isoformat(), (kyiv_13th + timedelta(hours=1)).isoformat())
    kyiv_12th = datetime(2026, 11, 12, 18, 0, tzinfo=KYIV)
    fake.seed_event("primary", "Kyiv 12th", kyiv_12th.isoformat(), (kyiv_12th + timedelta(hours=1)).isoformat())
    text = await _call(_exported(registry, ["calendar_today"]), "pincer_calendar_today")

    assert "Kyiv 13th" in text
    assert "Kyiv 12th" not in text


async def test_embedded_export_of_an_unregistered_tool_logs_a_warning(registry, caplog) -> None:
    agent = _agent(registry)
    server = SimpleNamespace(enabled=False, expose_tools=["no_such_tool"], sampling=SimpleNamespace(enabled=False))
    shell = EmbeddedMCPShell(agent=agent, mcp_config=SimpleNamespace(enabled=True, servers=[], server=server))
    with caplog.at_level(logging.DEBUG, logger="pincer.mcp.embedded"):
        await shell.start()
    await shell.stop()
    hits = [r for r in caplog.records if "no_such_tool" in r.getMessage()]
    assert [r.levelno for r in hits] == [logging.WARNING]


def test_default_exports_only_todays_calendar() -> None:
    """Owner ruling (PR #316 review): an install that never set ``expose_tools`` must not start giving
    MCP clients full calendar read and search — list/search are opt-in."""
    exposed = set(MCPServerExportConfig().expose_tools)
    assert "calendar_today" in exposed
    assert not {"google__list_events", "google__search_events"} & exposed
    assert not {"calendar_week", "calendar_create"} & exposed
    assert exposed == set(_parse_mcp_config({"server": {}}).server.expose_tools)  # both default paths agree


async def test_default_exports_missing_from_the_registry_log_no_warning(caplog) -> None:
    """An install without Google (or email) has none of those tools: defaults it lacks are not a warning."""
    agent = _agent(ToolRegistry())
    server = SimpleNamespace(
        enabled=False, expose_tools=list(MCPServerExportConfig().expose_tools), sampling=SimpleNamespace(enabled=False)
    )
    shell = EmbeddedMCPShell(agent=agent, mcp_config=SimpleNamespace(enabled=True, servers=[], server=server))
    with caplog.at_level(logging.DEBUG, logger="pincer.mcp"):
        await shell.start()
        _exported(ToolRegistry(), server.expose_tools)
    await shell.stop()
    missing = [r for r in caplog.records if "not in registry" in r.getMessage()]
    assert missing, "precondition: the default tools really were missing"
    assert [r.levelno for r in missing if r.levelno > logging.DEBUG] == []


@pytest.mark.parametrize(
    ("tool", "scope"),
    [
        ("calendar_today", "tools:read"),
        ("google__list_events", "tools:read"),
        ("google__search_events", "tools:read"),
        ("google__get_event", "tools:read"),
        ("google__create_event", "tools:write"),
        ("google__update_event", "tools:write"),
        ("google__move_event", "tools:write"),
        ("google__accept_event", "tools:write"),
        ("google__decline_event", "tools:write"),
        ("google__add_google_meet", "tools:write"),
        ("google__move_event", "tools:execute"),
        ("google__list_events", "tools:execute"),
        ("google__update_event", "tools:execute"),
    ],
)
def test_scopes_grant_workspace_calendar_tools(tool, scope) -> None:
    assert check_tool_scope(tool, scope)


def test_scopes_do_not_grant_delete_or_builtin_names() -> None:
    assert not check_tool_scope("google__delete_event", "tools:write")
    assert not check_tool_scope("google__create_event", "tools:read")
    assert not check_tool_scope("calendar_create", "tools:write")


def test_builtin_calendar_module_is_gone_and_unimported() -> None:
    assert importlib.util.find_spec("pincer.tools.builtin.calendar_tool") is None
    importers = [
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if "builtin.calendar_tool" in p.read_text(encoding="utf-8", errors="replace")
    ]
    assert importers == []


# ── What external clients are actually served (review #1, #8, #9) ─────────────


@pytest.fixture
def no_network(monkeypatch):
    """MCPServer registers tools for real; only the uvicorn serving loop is replaced."""

    async def _serve_forever(_self) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr("uvicorn.Server.serve", _serve_forever)


async def _served(server: MCPServer) -> tuple[set[str], str]:
    names = {t.name for t in await server.list_tools()}
    text = await _call(server, "pincer_calendar_today") if "pincer_calendar_today" in names else ""
    return names, text


def _mcp_server_of(shell) -> MCPServer | None:
    """The MCPServer a shell's core is serving, once it has started."""
    server = shell.core._server if shell.core is not None else None
    return server._mcp_server if server is not None else None


@contextlib.asynccontextmanager
async def _mcp_serve(server_cfg: MCPServerExportConfig):
    """`pincer mcp serve` (StandaloneMCPShell → MCPServiceCore) running in the background; yields its MCPServer."""
    from pincer.mcp.config import MCPConfig
    from pincer.mcp.standalone import StandaloneMCPShell

    shell = StandaloneMCPShell(mcp_config=MCPConfig(server=server_cfg))
    task = asyncio.create_task(shell.run())
    try:
        for _ in range(200):
            if _mcp_server_of(shell) is not None:
                break
            await asyncio.sleep(0.01)
        yield _mcp_server_of(shell)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@contextlib.asynccontextmanager
async def _embedded_serve(registry: ToolRegistry, server_cfg: MCPServerExportConfig):
    """EmbeddedMCPShell (→ MCPServiceCore) over *registry*, started; yields its MCPServer."""
    from pincer.mcp.config import MCPConfig

    shell = EmbeddedMCPShell(agent=_agent(registry), mcp_config=MCPConfig(server=server_cfg))
    await shell.start()
    try:
        yield _mcp_server_of(shell)
    finally:
        await shell.stop()


async def test_mcp_serve_serves_pincer_calendar_today(fake, google_token, no_network, monkeypatch) -> None:
    """`pincer mcp serve` with the server enabled."""
    monkeypatch.setattr("pincer.mcp.standalone._load_builtin_tools_into", lambda _registry: None)
    _seed_today(fake)
    async with _mcp_serve(MCPServerExportConfig(enabled=True)) as server:
        names, text = await _served(server)
    assert "pincer_calendar_today" in names
    assert "Lunch with Ana" in text
    assert "Tomorrow's call" not in text
    assert EDIT_HINT not in text


@pytest.mark.parametrize("alias", ["calendar_today", "pincer_calendar_today"])
async def test_embedded_server_enabled_serves_pincer_calendar_today(registry, fake, no_network, alias) -> None:
    _seed_today(fake)
    async with _embedded_serve(registry, MCPServerExportConfig(enabled=True, expose_tools=[alias])) as server:
        names, text = await _served(server)
    assert "pincer_calendar_today" in names
    assert "Lunch with Ana" in text
    assert EDIT_HINT not in text


async def test_mcp_serve_serves_its_configured_exports(fake, google_token, no_network, monkeypatch, caplog) -> None:
    """The core keys tools by MCP name (`pincer_load_skill`); the bare config name must still resolve (#323)."""

    async def load_skill(name: str) -> str:
        return f"skill:{name}"

    def _load(registry: ToolRegistry) -> None:
        registry.register(name="load_skill", description="Load a skill.", handler=load_skill)

    monkeypatch.setattr("pincer.mcp.standalone._load_builtin_tools_into", _load)
    with caplog.at_level(logging.DEBUG, logger="pincer.mcp"):
        async with _mcp_serve(MCPServerExportConfig(enabled=True, expose_tools=["load_skill"])) as server:
            names = {t.name for t in await server.list_tools()}
            text = served_text(await server.call_tool("pincer_load_skill", {"name": "tidy"}))
    assert "pincer_load_skill" in names
    assert text == "skill:tidy"
    assert not [r for r in caplog.records if "not in registry" in r.getMessage()]


async def test_embedded_server_enabled_serves_calendar_exports_without_the_edit_hint(
    registry, fake, no_network, caplog
) -> None:
    """A core-based server (EmbeddedMCPShell, enabled=True) serves the configured Workspace
    calendar tools, and their results carry no hint naming a tool the client lacks (#323)."""
    _seed_today(fake)
    exports = ["calendar_today", "google__list_events", "google__search_events", "google__get_event"]
    with caplog.at_level(logging.DEBUG, logger="pincer.mcp"):
        async with _embedded_serve(registry, MCPServerExportConfig(enabled=True, expose_tools=exports)) as server:
            names = {t.name for t in await server.list_tools()}
            texts = {
                "list": await _call(
                    server, "pincer_google__list_events", time_min=datetime.now(KYIV).date().isoformat()
                ),
                "search": await _call(server, "pincer_google__search_events", query="Lunch"),
                "get": await _call(server, "pincer_google__get_event", event_id="evt1"),
                "alias": await _call(server, "pincer_calendar_today"),
            }
    assert {f"pincer_{name}" for name in exports} <= names
    assert not [r for r in caplog.records if "not in registry" in r.getMessage()]
    for name, text in texts.items():
        assert "Lunch with Ana" in text, (name, text)
        assert EDIT_HINT not in text and "google__update_event" not in text, (name, text)


async def test_pincer_run_export_strips_the_edit_hint(registry, fake) -> None:
    """`pincer run` exports the real registry: clients get no hint naming a tool they lack
    (google__update_event is not exported, and would be pincer_google__update_event)."""
    _seed_today(fake)
    llm_text = await registry.execute("google__search_events", {"query": "Lunch"})
    assert llm_text.splitlines()[-1] == EDIT_HINT  # the model still gets it
    server = _exported(
        registry, ["calendar_today", "google__list_events", "google__search_events", "google__get_event"]
    )
    texts = {
        "list": await _call(server, "pincer_google__list_events", time_min=datetime.now(KYIV).date().isoformat()),
        "search": await _call(server, "pincer_google__search_events", query="Lunch"),
        "get": await _call(server, "pincer_google__get_event", event_id="evt1"),
        "alias": await _call(server, "pincer_calendar_today"),
    }
    for name, text in texts.items():
        assert "Lunch with Ana" in text, (name, text)
        assert EDIT_HINT not in text and "google__update_event" not in text, (name, text)


async def _long_listing(fake: FakeCalendarService, day: str) -> str:
    """Seed ``day`` so the list text before the hint is ~7850 chars (the registry cuts at 7900, inside the hint)."""
    first = datetime.fromisoformat(f"{day}T08:00:00").replace(tzinfo=KYIV)
    ids = [
        fake.seed_event(
            "primary",
            f"Event {n:02d} " + "x" * 140,
            (first + timedelta(minutes=15 * n)).isoformat(),
            (first + timedelta(minutes=15 * n + 10)).isoformat(),
        )
        for n in range(35)
    ]
    for _ in range(3):
        full = await google__list_events(FakeCalendarFactory(fake), time_min=day, time_max=day)
        body = full.removesuffix(f"\n{EDIT_HINT}")
        short = 7850 - len(body)
        if short == 0:
            return body
        event = fake.event("primary", ids[-1])
        event["summary"] = event["summary"][:short] if short < 0 else event["summary"] + "x" * short
    raise AssertionError(f"could not size the listing: {len(body)} chars")


async def test_a_truncated_listing_leaks_no_part_of_the_edit_hint_to_mcp(registry, fake) -> None:
    """The registry cuts results over 8000 chars at 7900: a hint appended and then stripped by exact
    suffix would leave its first words behind. MCP calls never get the hint in the first place."""
    day = "2026-11-20"
    body = await _long_listing(fake, day)
    llm_text = await registry.execute("google__list_events", {"time_min": day, "time_max": day})
    assert len(body) + 1 + len(EDIT_HINT) > 8000 and EDIT_HINT[:30] in llm_text  # precondition: the cut is in the hint
    assert EDIT_HINT not in llm_text
    server = _exported(registry, ["google__list_events"])

    text = await _call(server, "pincer_google__list_events", time_min=day, time_max=day)

    assert "Event 34" in text, text[-300:]
    assert EDIT_HINT[:30] not in text, text[-300:]


async def test_alias_without_a_factory_is_not_connected(registry, fake, monkeypatch) -> None:
    """A failed Google setup is cached for the process: never fall back to the clock's day."""
    monkeypatch.setattr("pincer.integrations.google.calendar_source._resolve", lambda: (None, "setup failed"))
    _seed_today(fake)
    server = _exported(registry, ["calendar_today"])

    assert "google__list_events" in registry.list_tools()
    assert await _call(server, "pincer_calendar_today") == NOT_CONNECTED


def test_shipped_pincer_toml_exports_only_todays_calendar() -> None:
    """pincer.toml (copied into the Docker image) overrides the defaults: list/search stay opt-in there too."""
    shipped = (SRC.parent / "pincer.toml").read_text(encoding="utf-8")
    exposed = tomllib.loads(shipped)["mcp"]["server"]["expose_tools"]
    assert "calendar_today" in exposed
    assert not {"google__list_events", "google__search_events"} & set(exposed)
    assert '# "google__list_events"' in shipped  # offered as an opt-in suggestion
    assert not {"calendar_week", "calendar_create"} & set(exposed)
    assert "calendar_create" not in shipped  # not even as a commented-out suggestion


def test_no_config_names_the_deleted_builtin_module() -> None:
    assert "builtin.calendar_tool" not in (SRC.parent / "pyproject.toml").read_text(encoding="utf-8")


def test_the_mcp_tool_context_cannot_be_changed_in_place() -> None:
    """Shared by every MCP call: a tool writing to it would leak into the next call."""
    with pytest.raises(TypeError):
        MCP_TOOL_CONTEXT[EDIT_HINT_KEY] = True  # type: ignore[index]
    assert dict(MCP_TOOL_CONTEXT) == {EDIT_HINT_KEY: False}
