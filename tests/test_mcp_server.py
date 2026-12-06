"""Tests for PincerMCPServer — lifecycle, properties, and integration with exporter."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pincer.mcp.config import MCPServerExportConfig
from pincer.mcp.server import PincerMCPServer

if TYPE_CHECKING:
    from collections.abc import Iterator

# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_config(**kwargs) -> MCPServerExportConfig:
    defaults = {
        "enabled": True,
        "host": "127.0.0.1",
        "port": 18800,
        "path": "/mcp",
        "expose_tools": ["web_search"],
    }
    defaults.update(kwargs)
    return MCPServerExportConfig(**defaults)


def _make_registry(tool_names: list[str] | None = None):
    from pincer.tools.registry import ToolRegistry

    reg = ToolRegistry()
    for name in tool_names or ["web_search"]:

        async def _handler(**_):
            return "ok"

        _handler.__name__ = name
        reg.register(name=name, description=f"Tool {name}", handler=_handler)
    return reg


def _make_server(**kwargs) -> PincerMCPServer:
    return PincerMCPServer(
        config=_make_config(),
        tool_registry=_make_registry(),
        **kwargs,
    )


# ── Config and properties ─────────────────────────────────────────────────────


def test_server_disabled_by_default():
    cfg = MCPServerExportConfig()
    assert cfg.enabled is False


def test_server_binds_localhost_by_default():
    cfg = MCPServerExportConfig()
    assert cfg.host == "127.0.0.1"


def test_server_endpoint_property():
    server = _make_server()
    assert server.endpoint == "http://127.0.0.1:18800/mcp"


def test_server_endpoint_custom_port():
    cfg = _make_config(port=9999, path="/api/mcp")
    server = PincerMCPServer(config=cfg, tool_registry=_make_registry())
    assert server.endpoint == "http://127.0.0.1:9999/api/mcp"


def test_server_not_running_before_start():
    server = _make_server()
    assert server.running is False


def test_server_exposed_tool_count_zero_before_start():
    server = _make_server()
    assert server.exposed_tool_count == 0


# ── Startup ───────────────────────────────────────────────────────────────────


@contextlib.contextmanager
def _patched(mock_cls: MagicMock, mock_uvicorn_server: MagicMock) -> Iterator[None]:
    with patch("mcp.server.mcpserver.MCPServer", mock_cls), patch("uvicorn.Server", mock_uvicorn_server):
        yield


def _fmcp_patch():
    """Patch MCPServer at its source (lazy import) and uvicorn, so start() never binds a port."""
    mock_fmcp = MagicMock()
    mock_fmcp.settings.log_level = "INFO"
    mock_cls = MagicMock(return_value=mock_fmcp)
    mock_uvicorn_server = MagicMock()
    mock_uvicorn_server.return_value.serve = AsyncMock()
    return _patched(mock_cls, mock_uvicorn_server), mock_fmcp


async def test_server_starts_on_configured_port():
    server = _make_server()
    ctx, _fmcp = _fmcp_patch()
    with ctx, patch("pincer.mcp.exporter.PincerToolExporter.export_to", return_value=1):
        await server.start()
        assert server.running is True
        await server.stop()


async def test_server_running_property_true_after_start():
    server = _make_server()
    ctx, _fmcp = _fmcp_patch()
    with ctx, patch("pincer.mcp.exporter.PincerToolExporter.export_to", return_value=2):
        await server.start()
        assert server.running is True
        assert server.exposed_tool_count == 2
        await server.stop()


async def test_server_exposes_only_whitelisted_tools():
    """Only tools in expose_tools are passed to the exporter."""
    from pincer.mcp.exporter import PincerToolExporter

    reg = _make_registry(["web_search", "email_send"])
    cfg = _make_config(expose_tools=["web_search"])
    server = PincerMCPServer(config=cfg, tool_registry=reg)

    captured_expose: list[str] = []
    orig_init = PincerToolExporter.__init__

    def _capture_init(self, tool_registry, expose_tools, **kwargs):
        captured_expose.extend(expose_tools)
        orig_init(self, tool_registry, expose_tools, **kwargs)

    ctx, _fmcp = _fmcp_patch()
    with (
        ctx,
        patch.object(PincerToolExporter, "__init__", _capture_init),
        patch.object(PincerToolExporter, "export_to", return_value=1),
    ):
        await server.start()
        await server.stop()

    assert "web_search" in captured_expose
    assert "email_send" not in captured_expose


# ── Shutdown ──────────────────────────────────────────────────────────────────


async def test_server_stop_cleans_up():
    server = _make_server()
    ctx, _fmcp = _fmcp_patch()
    with ctx, patch("pincer.mcp.exporter.PincerToolExporter.export_to", return_value=0):
        await server.start()
        assert server.running is True
        await server.stop()
        assert server.running is False
        assert server._serve_task is None


async def test_server_stop_no_op_when_not_started():
    server = _make_server()
    # Should not raise
    await server.stop()
    assert server.running is False


async def test_stop_cancels_background_task():
    server = _make_server()
    ctx, _fmcp = _fmcp_patch()
    with ctx, patch("pincer.mcp.exporter.PincerToolExporter.export_to", return_value=0):
        await server.start()
        task = server._serve_task
        assert task is not None
        await server.stop()
        assert task.done()


# ── Audit logging ─────────────────────────────────────────────────────────────


async def test_server_logs_start_stop_audit():
    mock_audit = MagicMock()
    mock_audit.log_connect = AsyncMock()
    mock_audit.log_disconnect = AsyncMock()
    server = _make_server(audit_logger=mock_audit)

    ctx, _fmcp = _fmcp_patch()
    with ctx, patch("pincer.mcp.exporter.PincerToolExporter.export_to", return_value=0):
        await server.start()
        await server.stop()

    mock_audit.log_connect.assert_called_once_with("mcp_server_export", success=True)
    mock_audit.log_disconnect.assert_called_once_with("mcp_server_export")


# ── Import guard ──────────────────────────────────────────────────────────────


async def test_server_handles_import_error():
    """start() raises RuntimeError when mcp package is not installed."""
    server = _make_server()
    with (
        patch.dict("sys.modules", {"mcp": None, "mcp.server": None, "mcp.server.mcpserver": None}),
        pytest.raises(RuntimeError, match="mcp package required"),
    ):
        await server.start()


# ── Auth wiring lands on the served app ───────────────────────────────────────


@contextlib.contextmanager
def _real_app_without_network() -> Iterator[MagicMock]:
    """Real MCPServer and ASGI app; only uvicorn is replaced. Yields the uvicorn.Config mock."""
    mock_config = MagicMock()
    mock_server = MagicMock()
    mock_server.return_value.serve = AsyncMock()
    with patch("uvicorn.Config", mock_config), patch("uvicorn.Server", mock_server):
        yield mock_config


async def _remote_get(app: Any, path: str, **kwargs: Any) -> Any:
    import httpx

    transport = httpx.ASGITransport(app=app, client=("203.0.113.7", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path, **kwargs)


async def test_served_app_is_the_one_carrying_the_legacy_auth_middleware():
    provider = MagicMock()
    provider.is_localhost.return_value = False
    provider.validate_token.return_value = False
    server = PincerMCPServer(
        config=_make_config(path="/api/mcp"), tool_registry=_make_registry(), auth_provider=provider
    )

    with _real_app_without_network() as uvicorn_config:
        await server.start()
        try:
            served_app = uvicorn_config.call_args.args[0]
            assert served_app is server._app
            assert uvicorn_config.call_args.kwargs["host"] == "127.0.0.1"
            assert uvicorn_config.call_args.kwargs["port"] == 18800

            response = await _remote_get(served_app, "/api/mcp")
            assert response.status_code == 401
            assert response.json() == {"error": "unauthorized"}
        finally:
            await server.stop()


async def test_served_app_is_the_one_carrying_the_oauth_middleware(tmp_path, monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    auth = SimpleNamespace(enabled=True, localhost_bypass=False, static_clients=[], dcr_enabled=False)
    server = PincerMCPServer(config=_make_config(auth=auth), tool_registry=_make_registry())

    with _real_app_without_network() as uvicorn_config:
        await server.start()
        try:
            served_app = uvicorn_config.call_args.args[0]
            assert served_app is server._app

            unauthenticated = await _remote_get(served_app, "/mcp")
            assert unauthenticated.status_code == 401
            assert "resource_metadata" in unauthenticated.headers["WWW-Authenticate"]

            metadata = await _remote_get(served_app, "/.well-known/oauth-authorization-server")
            assert metadata.status_code == 200
            assert metadata.json()["issuer"] == "http://127.0.0.1:18800"
        finally:
            await server.stop()
