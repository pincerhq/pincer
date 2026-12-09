"""Tests for MCPClientManager — lifecycle, parallel startup, health loop, reconnection."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp_fakes import FakeClientSession, FakeTransport

from pincer.mcp.config import MCPConfig, MCPServerConfig, MCPTransport
from pincer.mcp.manager import MCPClientManager
from pincer.tools.registry import ToolRegistry


def _make_config(*names: str) -> MCPConfig:
    servers = [MCPServerConfig(name=n, transport=MCPTransport.STDIO, command="echo") for n in names]
    return MCPConfig(servers=servers)


def _make_manager(cfg: MCPConfig) -> MCPClientManager:
    registry = ToolRegistry()
    return MCPClientManager(cfg, registry, audit_logger=None)


# ── Disabled config ───────────────────────────────────────────────────────────


async def test_start_returns_empty_when_disabled() -> None:
    cfg = MCPConfig(enabled=False)
    manager = _make_manager(cfg)
    results = await manager.start()
    assert results == {}


async def test_start_returns_empty_when_no_servers() -> None:
    cfg = MCPConfig(enabled=True, servers=[])
    manager = _make_manager(cfg)
    results = await manager.start()
    assert results == {}


# ── Successful startup ────────────────────────────────────────────────────────


async def test_start_connects_all_servers() -> None:
    cfg = _make_config("server1", "server2")
    manager = _make_manager(cfg)

    mock_session = MagicMock()
    mock_session.connected = True
    mock_session.tools = []
    mock_session.connect = AsyncMock()
    mock_session.disconnect = AsyncMock()
    mock_session.health_check = AsyncMock(return_value=True)

    with patch("pincer.mcp.manager.MCPClientSession", return_value=mock_session):
        results = await manager.start()

    assert results == {"server1": True, "server2": True}
    await manager.stop()


# ── Failed startup (graceful degradation) ────────────────────────────────────


async def test_failed_server_does_not_block_startup() -> None:
    cfg = _make_config("good", "bad")
    manager = _make_manager(cfg)

    call_count = 0

    async def connect_or_fail():
        nonlocal call_count
        call_count += 1
        if call_count % 2 == 0:  # "bad" server
            raise ConnectionError("refused")

    mock_session = MagicMock()
    mock_session.connected = True
    mock_session.tools = []
    mock_session.connect = connect_or_fail
    mock_session.disconnect = AsyncMock()

    with patch("pincer.mcp.manager.MCPClientSession", return_value=mock_session):
        results = await manager.start()

    # One succeeded, one failed
    assert True in results.values()
    assert False in results.values()
    await manager.stop()


def _http_manager(*names: str) -> MCPClientManager:
    servers = [
        MCPServerConfig(name=n, transport=MCPTransport.STREAMABLE_HTTP, url=f"http://{n}.invalid/mcp", max_retries=1)
        for n in names
    ]
    return _make_manager(MCPConfig(servers=servers))


def _patch_sdk(transports: dict[str, FakeTransport]) -> contextlib.ExitStack:
    """Real MCPClientSession objects over fake transports, one per server name."""

    async def _fake_connect_http(self: Any, stack: contextlib.AsyncExitStack, *_sdk: Any) -> Any:
        return await transports[self.name].connect_http(stack)

    patches = contextlib.ExitStack()
    patches.enter_context(patch("mcp.ClientSession", FakeClientSession))
    patches.enter_context(patch("pincer.mcp.client.MCPClientSession._connect_http", _fake_connect_http))
    return patches


async def test_unreachable_server_does_not_take_down_the_others() -> None:
    """A transport that fails the way the SDK's streamable-HTTP client does
    (cancelling from its own task group) must only fail its own server."""
    manager = _http_manager("bad", "good")
    transports = {"bad": FakeTransport(fail_on_open=True), "good": FakeTransport()}

    with _patch_sdk(transports):
        # asyncio.timeout, not an anyio scope: start() leaves its health task group open.
        async with asyncio.timeout(5):
            results = await manager.start()

    assert results == {"bad": False, "good": True}
    assert (await manager.get_session("good")).connected is True
    with pytest.raises(ValueError, match="not connected"):
        await manager.get_session("bad")

    await manager.stop()
    assert transports["good"].closed is True


async def test_server_that_failed_at_startup_is_retried_by_health_checks() -> None:
    """A server that was unreachable at boot must come back once it is reachable."""
    manager = _http_manager("late")
    transports = {"late": FakeTransport(fail_on_open=True)}

    with _patch_sdk(transports):
        async with asyncio.timeout(5):
            results = await manager.start()
        assert results == {"late": False}

        transports["late"] = FakeTransport()  # the server is up now
        await manager._run_health_checks()

    assert (await manager.get_session("late")).connected is True
    assert "late" not in manager._disabled
    await manager.stop()
    assert transports["late"].closed is True


async def test_reconnect_closes_the_replaced_session() -> None:
    manager = _http_manager("srv")
    first = FakeTransport()
    transports = {"srv": first}

    with _patch_sdk(transports):
        await manager.start()
        transports["srv"] = FakeTransport()
        await manager._reconnect("srv")

    assert first.closed is True
    assert (await manager.get_session("srv")).connected is True
    await manager.stop()


async def test_the_memory_tools_stay_registered_while_a_reconnect_closes_the_replaced_session() -> None:
    """A turn that starts while the old connection is being closed must still find the memory server's tools in the
    registry: a core set without them changes the declared tools (a cache write) and changes back a moment later."""
    from pincer.config import Settings
    from pincer.tools.selection import ToolSelector

    manager = _make_manager(_make_config("memsrv"))
    settings = Settings(telegram_bot_token="123456:TEST", memory_mcp_server="memsrv", tool_selection_default=[])  # type: ignore[arg-type]
    selector = ToolSelector(manager, settings)
    seen_cores: list[list[str]] = []

    def _session() -> MagicMock:
        session = MagicMock()
        session.name = "memsrv"
        session.config = manager.config.servers[0]
        session.tools = [_FakeMCPTool("store")]
        session.connected = True
        session.connect = AsyncMock()
        return session

    old, new = _session(), _session()

    async def _disconnect_old() -> None:
        await asyncio.sleep(0)  # a real transport close yields: a turn can start here
        seen_cores.append(selector.core(manager.tool_registry.get_schemas()))

    old.disconnect = _disconnect_old
    new.disconnect = AsyncMock()
    sessions = iter([old, new])
    with patch("pincer.mcp.manager.MCPClientSession", side_effect=lambda *_a, **_k: next(sessions)):
        await manager.start()
        assert selector.core(manager.tool_registry.get_schemas()) == ["memsrv__store"]  # precondition
        await manager._reconnect("memsrv")

    assert seen_cores == [["memsrv__store"]]  # the window was reached, and the tool was there
    assert selector.core(manager.tool_registry.get_schemas()) == ["memsrv__store"]  # and after the swap
    await manager.stop()


@dataclass
class _FakeMCPTool:
    name: str
    description: str = "A test tool"
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    annotations: Any = None
    meta: dict[str, Any] | None = None


# ── Stop / cleanup ────────────────────────────────────────────────────────────


async def test_stop_deregisters_tools() -> None:
    async def _noop_handler() -> str:
        return ""

    registry = ToolRegistry()
    registry.register(
        name="github__list_repos",
        description="List repos",
        handler=_noop_handler,
    )
    cfg = _make_config("github")
    manager = MCPClientManager(cfg, registry, audit_logger=None)

    mock_session = MagicMock()
    mock_session.connected = True
    mock_session.tools = []
    mock_session.connect = AsyncMock()
    mock_session.disconnect = AsyncMock()

    mock_bridge = MagicMock()
    mock_bridge.register_tools = MagicMock(return_value=0)
    mock_bridge.deregister_tools = MagicMock()

    with (
        patch("pincer.mcp.manager.MCPClientSession", return_value=mock_session),
        patch("pincer.mcp.manager.MCPToolBridge", return_value=mock_bridge),
    ):
        await manager.start()
        await manager.stop()

    mock_bridge.deregister_tools.assert_called()


# ── Session access ────────────────────────────────────────────────────────────


async def test_get_session_raises_for_unknown_server() -> None:
    cfg = MCPConfig()
    manager = _make_manager(cfg)
    with pytest.raises(ValueError, match="not connected"):
        await manager.get_session("nonexistent")


async def test_get_session_returns_connected_session() -> None:
    cfg = _make_config("myserver")
    manager = _make_manager(cfg)

    mock_session = MagicMock()
    mock_session.connected = True
    mock_session.tools = []
    mock_session.connect = AsyncMock()
    mock_session.disconnect = AsyncMock()

    with (
        patch("pincer.mcp.manager.MCPClientSession", return_value=mock_session),
        patch("pincer.mcp.manager.MCPToolBridge"),
    ):
        await manager.start()
        session = await manager.get_session("myserver")

    assert session is mock_session
    await manager.stop()


# ── list_servers ──────────────────────────────────────────────────────────────


async def test_list_servers_includes_all_configured() -> None:
    cfg = _make_config("srv1", "srv2")
    manager = _make_manager(cfg)

    statuses = await manager.list_servers()
    names = [s["name"] for s in statuses]
    assert "srv1" in names
    assert "srv2" in names
    # Not connected yet → all show False
    for s in statuses:
        assert s["connected"] is False
        assert s["instructions"] is None


async def test_list_servers_propagates_connected_session_instructions() -> None:
    cfg = _make_config("srv")
    manager = _make_manager(cfg)

    mock_session = MagicMock()
    mock_session.connected = True
    mock_session.tools = []
    mock_session.instructions = "Use ocr_document_text for a quick plain-text read."
    manager._sessions["srv"] = mock_session

    statuses = await manager.list_servers()
    by_name = {s["name"]: s for s in statuses}
    assert by_name["srv"]["instructions"] == "Use ocr_document_text for a quick plain-text read."


async def test_list_servers_instructions_none_for_connected_session_without_them() -> None:
    cfg = _make_config("srv")
    manager = _make_manager(cfg)

    mock_session = MagicMock()
    mock_session.connected = True
    mock_session.tools = []
    mock_session.instructions = None
    manager._sessions["srv"] = mock_session

    statuses = await manager.list_servers()
    by_name = {s["name"]: s for s in statuses}
    assert by_name["srv"]["instructions"] is None


# ── Reconnection ──────────────────────────────────────────────────────────────


async def test_disabled_after_max_retries_exceeded() -> None:
    cfg = _make_config("fragile")
    manager = _make_manager(cfg)

    failing_session = MagicMock()
    failing_session.config = cfg.servers[0]
    failing_session.connect = AsyncMock(side_effect=ConnectionError("always fails"))
    failing_session.disconnect = AsyncMock()

    manager._sessions["fragile"] = failing_session

    # Simulate reconnect — will exhaust max_retries=2
    await manager._reconnect("fragile")

    assert "fragile" in manager._disabled


async def test_start_skips_disabled_servers() -> None:
    """Servers with enabled=False are not connected."""
    from pincer.mcp.config import MCPServerConfig, MCPTransport

    servers = [
        MCPServerConfig(name="active", transport=MCPTransport.STDIO, command="echo"),
        MCPServerConfig(name="inactive", transport=MCPTransport.STDIO, command="echo", enabled=False),
    ]
    from pincer.mcp.config import MCPConfig

    cfg = MCPConfig(servers=servers)
    manager = _make_manager(cfg)

    mock_session = MagicMock()
    mock_session.connected = True
    mock_session.tools = []
    mock_session.connect = AsyncMock()
    mock_session.disconnect = AsyncMock()

    with patch("pincer.mcp.manager.MCPClientSession", return_value=mock_session):
        results = await manager.start()

    assert "active" in results
    assert "inactive" not in results
    await manager.stop()


async def test_stop_cancels_health_task() -> None:
    """stop() cancels the background health loop task."""
    cfg = _make_config("srv")
    manager = _make_manager(cfg)

    mock_session = MagicMock()
    mock_session.connected = True
    mock_session.tools = []
    mock_session.connect = AsyncMock()
    mock_session.disconnect = AsyncMock()

    with (
        patch("pincer.mcp.manager.MCPClientSession", return_value=mock_session),
        patch("pincer.mcp.manager.MCPToolBridge"),
    ):
        await manager.start()
        assert manager._task_group is not None
        assert manager._task_group_ctx is not None
        await manager.stop()
        assert manager._task_group is None


async def test_health_loop_reconnects_on_failure() -> None:
    """When health check fails, _reconnect is called for that server."""
    cfg = _make_config("srv")
    manager = _make_manager(cfg)

    mock_session = MagicMock()
    mock_session.health_check = AsyncMock(return_value=False)

    manager._sessions["srv"] = mock_session

    reconnect_called = []

    async def fake_reconnect(name: str) -> None:
        reconnect_called.append(name)

    manager._reconnect = fake_reconnect  # type: ignore[method-assign]
    await manager._run_health_checks()

    assert "srv" in reconnect_called


async def test_tools_changed_re_registers() -> None:
    """_handle_tools_changed refreshes tools on the session and updates bridge."""
    cfg = _make_config("srv")
    manager = _make_manager(cfg)

    mock_session = MagicMock()
    mock_session.refresh_tools = AsyncMock()

    mock_bridge = MagicMock()
    mock_bridge.update_tools = MagicMock(return_value=3)

    manager._sessions["srv"] = mock_session
    manager._bridges["srv"] = mock_bridge

    await manager._handle_tools_changed("srv")

    mock_session.refresh_tools.assert_called_once()
    mock_bridge.update_tools.assert_called_once()


async def test_tools_changed_unknown_server_no_error() -> None:
    """_handle_tools_changed for an unknown server logs a warning but doesn't raise."""
    cfg = MCPConfig()
    manager = _make_manager(cfg)
    # Should not raise
    await manager._handle_tools_changed("unknown")


async def test_total_tool_count() -> None:
    """total_tool_count() returns sum of tools across connected sessions."""
    cfg = _make_config("srv")
    manager = _make_manager(cfg)

    mock_session = MagicMock()
    mock_session.connected = True
    mock_session.tools = [MagicMock(), MagicMock(), MagicMock()]  # 3 tools

    manager._sessions["srv"] = mock_session
    assert manager.total_tool_count() == 3


async def test_stop_disconnect_exception_is_handled() -> None:
    """If a session raises during disconnect in stop(), it's caught and logged."""
    cfg = _make_config("flaky")
    manager = _make_manager(cfg)

    mock_session = MagicMock()
    mock_session.disconnect = AsyncMock(side_effect=RuntimeError("gone"))

    mock_bridge = MagicMock()
    mock_bridge.deregister_tools = MagicMock()

    manager._sessions["flaky"] = mock_session
    manager._bridges["flaky"] = mock_bridge

    # Should not raise
    await manager.stop()
    mock_bridge.deregister_tools.assert_called()


async def test_run_health_checks_skips_disabled() -> None:
    """_run_health_checks does not ping servers in the disabled set."""
    cfg = _make_config("broken")
    manager = _make_manager(cfg)

    mock_session = MagicMock()
    mock_session.health_check = AsyncMock(return_value=False)
    manager._sessions["broken"] = mock_session
    manager._disabled.add("broken")

    await manager._run_health_checks()
    mock_session.health_check.assert_not_called()


async def test_reconnect_no_op_for_unknown_server() -> None:
    """_reconnect returns immediately if the server is not in _sessions."""
    cfg = MCPConfig()
    manager = _make_manager(cfg)
    # Should not raise
    await manager._reconnect("ghost")


async def test_reconnect_succeeds_on_first_attempt() -> None:
    """Successful reconnect updates the session and bridge."""
    cfg = _make_config("recoverable")
    manager = _make_manager(cfg)

    old_session = MagicMock()
    old_session.config = cfg.servers[0]
    old_session.disconnect = AsyncMock()

    new_session = MagicMock()
    new_session.connected = True
    new_session.tools = []
    new_session.connect = AsyncMock()

    old_bridge = MagicMock()
    old_bridge.deregister_tools = MagicMock()

    manager._sessions["recoverable"] = old_session
    manager._bridges["recoverable"] = old_bridge

    with (
        patch("pincer.mcp.manager.MCPClientSession", return_value=new_session),
        patch("pincer.mcp.manager.MCPToolBridge") as mock_bridge_cls,
    ):
        mock_new_bridge = MagicMock()
        mock_new_bridge.register_tools = MagicMock(return_value=0)
        mock_bridge_cls.return_value = mock_new_bridge
        await manager._reconnect("recoverable")

    assert manager._sessions["recoverable"] is new_session
    old_bridge.deregister_tools.assert_called_once()
    mock_new_bridge.register_tools.assert_called_once()


async def test_disabled_deregisters_bridge_tools() -> None:
    """When max retries are exhausted, the bridge's tools are deregistered."""
    cfg = _make_config("doomed")
    manager = _make_manager(cfg)

    failing_session = MagicMock()
    failing_session.config = cfg.servers[0]
    failing_session.connect = AsyncMock(side_effect=ConnectionError("always fails"))

    mock_bridge = MagicMock()
    mock_bridge.deregister_tools = MagicMock()

    manager._sessions["doomed"] = failing_session
    manager._bridges["doomed"] = mock_bridge

    await manager._reconnect("doomed")

    assert "doomed" in manager._disabled
    mock_bridge.deregister_tools.assert_called()


async def test_health_loop_suppresses_generic_exceptions() -> None:
    """Generic exceptions from _run_health_checks don't kill the health loop task."""
    cfg = _make_config("srv")
    manager = _make_manager(cfg)

    call_count = 0

    async def failing_health_checks():
        nonlocal call_count
        call_count += 1
        raise RuntimeError("transient error")

    # Start the health loop as a real task so we can cancel it from outside
    with (
        patch.object(manager, "_run_health_checks", failing_health_checks),
        patch("pincer.mcp.manager._HEALTH_INTERVAL_SECONDS", 0),
    ):
        task = asyncio.create_task(manager._health_loop())
        # Give the loop a few iterations
        for _ in range(5):
            await asyncio.sleep(0)
        import contextlib

        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    # Loop should have called health checks multiple times without dying
    assert call_count >= 2


# ── Notification handler ──────────────────────────────────────────────────────


async def test_set_notification_handler_applies_to_connected_sessions() -> None:
    cfg = _make_config("server1", "server2")
    manager = _make_manager(cfg)
    created: dict[str, MagicMock] = {}

    def _new_session(srv_config: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        session = MagicMock()
        session.connected = True
        session.tools = []
        session.connect = AsyncMock()
        session.disconnect = AsyncMock()
        created[srv_config.name] = session
        return session

    with patch("pincer.mcp.manager.MCPClientSession", side_effect=_new_session):
        await manager.start()

    handler = AsyncMock()
    manager.set_notification_handler(handler)

    for session in created.values():
        session.set_notification_handler.assert_called_with(handler)

    await manager.stop()


async def test_set_notification_handler_applied_to_newly_connected_sessions() -> None:
    """Handler set before start() must still reach sessions connected afterward."""
    cfg = _make_config("server1")
    manager = _make_manager(cfg)
    created: dict[str, MagicMock] = {}

    handler = AsyncMock()
    manager.set_notification_handler(handler)

    def _new_session(srv_config: Any, *_args: Any, **_kwargs: Any) -> MagicMock:
        session = MagicMock()
        session.connected = True
        session.tools = []
        session.connect = AsyncMock()
        session.disconnect = AsyncMock()
        created[srv_config.name] = session
        return session

    with patch("pincer.mcp.manager.MCPClientSession", side_effect=_new_session):
        await manager.start()

    created["server1"].set_notification_handler.assert_called_once_with(handler)

    await manager.stop()


async def test_reconnect_applies_notification_handler_to_new_session() -> None:
    cfg = _make_config("srv")
    manager = _make_manager(cfg)

    old_session = MagicMock()
    old_session.config = cfg.servers[0]
    manager._sessions["srv"] = old_session

    handler = AsyncMock()
    manager.set_notification_handler(handler)

    new_session = MagicMock()
    new_session.connect = AsyncMock()

    with patch("pincer.mcp.manager.MCPClientSession", return_value=new_session):
        await manager._reconnect("srv")

    new_session.set_notification_handler.assert_called_once_with(handler)


def test_tool_names_returns_the_registered_names_of_a_server_while_it_reconnects() -> None:
    """The tools stay in the registry until a reconnect replaces them, so they stay named: the selector's core set
    (declared tools, byte-identical across requests) must not lose them for the length of an outage."""
    manager = _make_manager(_make_config("srv"))
    assert manager.tool_names("srv") == []  # never connected: nothing registered

    session = MagicMock(connected=True)
    bridge = MagicMock(registered_names=["srv__memory_store", "srv__memory_search"])
    manager._sessions["srv"] = session
    manager._bridges["srv"] = bridge
    assert manager.tool_names("srv") == ["srv__memory_store", "srv__memory_search"]

    session.connected = False  # dropped: the registry still holds them
    assert manager.tool_names("srv") == ["srv__memory_store", "srv__memory_search"]

    bridge.registered_names = []  # deregistered (a reconnect replacing them, or a disabled server)
    assert manager.tool_names("srv") == []


def test_has_tool_is_true_only_for_a_connected_server_that_offers_it() -> None:
    from types import SimpleNamespace

    manager = _make_manager(_make_config("srv"))
    assert manager.has_tool("srv", "tool_index_search") is False  # no session yet

    session = MagicMock(connected=True, tools=[SimpleNamespace(name="memory_store")])
    manager._sessions["srv"] = session
    assert manager.has_tool("srv", "tool_index_search") is False  # connected, but an older image without the index

    session.tools = [SimpleNamespace(name="memory_store"), SimpleNamespace(name="tool_index_search")]
    assert manager.has_tool("srv", "tool_index_search") is True

    session.connected = False
    assert manager.has_tool("srv", "tool_index_search") is False


async def test_tool_counts_skip_internal_tools() -> None:
    """tool_index_* are hidden from the LLM, so the prompt's per-server count must not include them."""
    from types import SimpleNamespace

    manager = _make_manager(_make_config("srv"))
    tools = [
        SimpleNamespace(name="memory_store", meta=None),
        SimpleNamespace(name="tool_index_search", meta={"pincer_internal": True}),
    ]
    manager._sessions["srv"] = MagicMock(connected=True, tools=tools, instructions=None)

    assert manager.total_tool_count() == 1
    assert (await manager.list_servers())[0]["tool_count"] == 1
