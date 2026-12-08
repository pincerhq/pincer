"""Tests for PincerMCPServer — lifecycle, properties, and integration with exporter."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pincer.mcp.auth.models import AuthServerConfig
from pincer.mcp.config import MCPServerExportConfig
from pincer.mcp.server import PincerMCPServer

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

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


async def _remote(app: Any, method: str, path: str, **kwargs: Any) -> Any:
    """A request to *app* from a non-localhost client."""
    import httpx

    transport = httpx.ASGITransport(app=app, client=("203.0.113.7", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.request(method, path, **kwargs)


async def _remote_get(app: Any, path: str, **kwargs: Any) -> Any:
    return await _remote(app, "GET", path, **kwargs)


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
            assert uvicorn_config.call_args.kwargs["host"] == "127.0.0.1"
            assert uvicorn_config.call_args.kwargs["port"] == 18800

            response = await _remote_get(served_app, "/api/mcp")
            assert response.status_code == 401
            assert response.json() == {"error": "unauthorized"}
        finally:
            await server.stop()


def _legacy_provider(*, localhost: bool = False, issued: str | None = None, valid: bool = False) -> MagicMock:
    provider = MagicMock()
    provider.is_localhost.return_value = localhost
    provider.issue_token.return_value = issued
    provider.validate_token.return_value = valid
    return provider


@contextlib.asynccontextmanager
async def _legacy_served(provider: MagicMock) -> AsyncIterator[Any]:
    """The served app of a started server with the legacy auth provider."""
    server = PincerMCPServer(config=_make_config(), tool_registry=_make_registry(), auth_provider=provider)
    with _real_app_without_network() as uvicorn_config:
        await server.start()
        try:
            yield uvicorn_config.call_args.args[0]
        finally:
            await server.stop()


async def test_legacy_auth_lets_localhost_through_without_a_token():
    provider = _legacy_provider(localhost=True)
    async with _legacy_served(provider) as app:
        response = await _remote_get(app, "/not-mcp")
    assert response.status_code == 404  # reached the app, not stopped by auth
    provider.is_localhost.assert_called_with("203.0.113.7")
    provider.validate_token.assert_not_called()


async def test_legacy_auth_issues_a_token_for_valid_client_credentials():
    provider = _legacy_provider(issued="tok-1")
    async with _legacy_served(provider) as app:
        response = await _remote(app, "POST", "/oauth/token", data={"client_id": "cid", "client_secret": "s3cret"})
    assert response.status_code == 200
    assert response.json() == {"access_token": "tok-1", "token_type": "Bearer"}
    provider.issue_token.assert_called_once_with("cid", "s3cret")


async def test_legacy_auth_refuses_a_token_for_bad_client_credentials():
    provider = _legacy_provider(issued=None)
    async with _legacy_served(provider) as app:
        response = await _remote(app, "POST", "/oauth/token", data={"client_id": "cid", "client_secret": "wrong"})
    assert response.status_code == 401
    assert response.json() == {"error": "invalid_client"}


async def test_legacy_auth_refuses_an_invalid_bearer_token():
    provider = _legacy_provider(valid=False)
    async with _legacy_served(provider) as app:
        response = await _remote_get(app, "/mcp", headers={"Authorization": "Bearer forged"})
    assert response.status_code == 401
    assert response.json() == {"error": "invalid_token"}
    provider.validate_token.assert_called_once_with("forged")


async def test_legacy_auth_lets_a_valid_bearer_token_through():
    provider = _legacy_provider(valid=True)
    async with _legacy_served(provider) as app:
        response = await _remote_get(app, "/not-mcp", headers={"Authorization": "Bearer good"})
    assert response.status_code == 404  # reached the app, not stopped by auth
    provider.validate_token.assert_called_once_with("good")


def _oauth_auth() -> AuthServerConfig:
    """OAuth on, no localhost bypass (test clients look remote anyway), no dynamic registration."""
    return AuthServerConfig(enabled=True, localhost_bypass=False, dcr_enabled=False)


async def _assert_oauth_served(served_app: Any) -> None:
    unauthenticated = await _remote_get(served_app, "/mcp")
    assert unauthenticated.status_code == 401
    assert "resource_metadata" in unauthenticated.headers["WWW-Authenticate"]

    metadata = await _remote_get(served_app, "/.well-known/oauth-authorization-server")
    assert metadata.status_code == 200
    assert metadata.json()["issuer"] == "http://127.0.0.1:18800"


async def test_served_app_is_the_one_carrying_the_oauth_middleware(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    server = PincerMCPServer(config=_make_config(auth=_oauth_auth()), tool_registry=_make_registry())

    with _real_app_without_network() as uvicorn_config:
        await server.start()
        try:
            await _assert_oauth_served(uvicorn_config.call_args.args[0])
        finally:
            await server.stop()


async def test_oauth_from_pincer_toml_reaches_the_served_app(tmp_path, monkeypatch):
    """[mcp.server.auth] in pincer.toml, as documented, turns OAuth on for the served app."""
    from pincer.mcp.config import load_mcp_config

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    (tmp_path / "pincer.toml").write_text(
        "[mcp.server]\nenabled = true\n[mcp.server.auth]\nenabled = true\nlocalhost_bypass = false\n"
    )
    server = PincerMCPServer(config=load_mcp_config(tmp_path).server, tool_registry=_make_registry())

    with _real_app_without_network() as uvicorn_config:
        await server.start()
        try:
            await _assert_oauth_served(uvicorn_config.call_args.args[0])
        finally:
            await server.stop()


# ── Auth wiring failure: refuse to serve ──────────────────────────────────────


@contextlib.asynccontextmanager
async def _refuses_to_serve(server: PincerMCPServer, caplog: Any) -> AsyncIterator[pytest.ExceptionInfo[RuntimeError]]:
    """Run ``server.start()`` and check it raised, logged at ERROR, and served nothing."""
    with _real_app_without_network() as uvicorn_config, caplog.at_level("ERROR", logger="pincer.mcp.server"):
        with pytest.raises(RuntimeError, match="auth setup failed") as exc_info:
            await server.start()
        uvicorn_config.assert_not_called()
    assert server.running is False
    assert any("auth setup failed" in r.getMessage() for r in caplog.records)
    yield exc_info


async def test_oauth_wiring_failure_stops_start_and_does_not_serve(tmp_path, monkeypatch, caplog):
    # ~/.pincer is a file, so TokenService can't create the signing key under it.
    (tmp_path / ".pincer").write_text("not a directory")
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    audit = AsyncMock()
    config = _make_config(auth=_oauth_auth())
    server = PincerMCPServer(config=config, tool_registry=_make_registry(), audit_logger=audit)

    async with _refuses_to_serve(server, caplog) as exc_info:
        assert isinstance(exc_info.value.__cause__, OSError)
    audit.log_connect.assert_awaited_once_with("mcp_server_export", success=False)


async def test_legacy_auth_wiring_failure_stops_start_and_does_not_serve(caplog):
    audit = AsyncMock()
    server = PincerMCPServer(
        config=_make_config(), tool_registry=_make_registry(), auth_provider=MagicMock(), audit_logger=audit
    )

    with patch("starlette.applications.Starlette.add_middleware", side_effect=RuntimeError("boom")):
        async with _refuses_to_serve(server, caplog) as exc_info:
            assert str(exc_info.value.__cause__) == "boom"
    audit.log_connect.assert_awaited_once_with("mcp_server_export", success=False)


async def test_auth_middleware_that_cannot_be_built_stops_start(tmp_path, monkeypatch, caplog):
    """Starlette builds middleware on the first request; start() must surface the failure first."""
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    server = PincerMCPServer(config=_make_config(auth=_oauth_auth()), tool_registry=_make_registry())

    with patch("pincer.mcp.auth.MCPAuthMiddleware.__init__", side_effect=TypeError("bad middleware")):
        async with _refuses_to_serve(server, caplog) as exc_info:
            assert str(exc_info.value.__cause__) == "bad middleware"


async def test_bad_auth_table_stops_start(tmp_path, caplog):
    from pincer.mcp.config import load_mcp_config

    (tmp_path / "pincer.toml").write_text("[mcp.server]\nenabled = true\n[mcp.server.auth]\nenable = true\n")
    server = PincerMCPServer(config=load_mcp_config(tmp_path).server, tool_registry=_make_registry())

    async with _refuses_to_serve(server, caplog) as exc_info:
        assert isinstance(exc_info.value.__cause__, ValueError)
