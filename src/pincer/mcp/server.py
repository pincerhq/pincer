"""
PincerMCPServer — exposes Pincer built-in tools as an MCP server.

External MCP clients (Claude Desktop, Cursor, VS Code) connect to this server
and can call Pincer tools. Approval-gated tools prompt the user through their
active messaging channel before executing.

Binds to 127.0.0.1 by default (localhost-only for security).
Server is disabled by default; set [mcp.server] enabled = true in pincer.toml.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any, NoReturn

from pincer.mcp.exporter import PincerToolExporter

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from mcp.server.mcpserver import MCPServer
    from starlette.applications import Starlette

    from pincer.core.approval import ApprovalOutcome
    from pincer.mcp.auth import MCPAuthProvider
    from pincer.mcp.auth.models import AuthServerConfig
    from pincer.mcp.config import MCPServerExportConfig
    from pincer.mcp.prompts import PromptRegistry
    from pincer.mcp.resources import ResourceRegistry
    from pincer.mcp.sampling import SamplingHandler
    from pincer.tools.registry import ToolRegistry

logger = logging.getLogger("pincer.mcp.server")


class PincerMCPServer:
    """
    Manages the lifecycle of Pincer's outbound MCP server.

    Usage::

        server = PincerMCPServer(
            config=export_cfg,
            tool_registry=tool_registry,
            approval_callback=approval_fn,
            ask_user_callback=ask_user_fn,
        )
        await server.start()
        # ... agent runs ...
        await server.stop()
    """

    def __init__(
        self,
        config: MCPServerExportConfig,
        tool_registry: ToolRegistry,
        approval_callback: Callable[[str, dict[str, Any]], Awaitable[bool | ApprovalOutcome]] | None = None,
        ask_user_callback: Callable[[str], Awaitable[str]] | None = None,
        audit_logger: Any | None = None,
        auth_provider: MCPAuthProvider | None = None,
        resource_registry: ResourceRegistry | None = None,
        prompt_registry: PromptRegistry | None = None,
        sampling_handler: SamplingHandler | None = None,
    ) -> None:
        self._config = config
        self._tool_registry = tool_registry
        self._approval_callback = approval_callback
        self._ask_user_callback = ask_user_callback
        self._audit_logger = audit_logger
        self._auth_provider = auth_provider
        self._resource_registry = resource_registry
        self._prompt_registry = prompt_registry
        self._sampling_handler = sampling_handler

        self._mcp_server: MCPServer | None = None
        self._serve_task: asyncio.Task[None] | None = None
        self._exposed_count: int = 0

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def start(self) -> None:
        """Initialize the MCP server, register tools, start serving in a background task.

        Raises:
            RuntimeError: the ``mcp`` package is not installed, or auth is configured (an
                ``[mcp.server.auth]`` table, or an ``auth_provider``) but could not be set up.
                Nothing is served in either case.
        """
        try:
            from mcp.server.mcpserver import MCPServer
        except ImportError as e:
            raise RuntimeError("mcp package required to run MCP server: uv pip install 'pincer-agent[mcp]'") from e

        from pincer.mcp.serving import streamable_http_app, uvicorn_server

        server = self._mcp_server = MCPServer("Pincer Agent")

        exporter = PincerToolExporter(
            tool_registry=self._tool_registry,
            expose_tools=self._config.expose_tools,
            approval_callback=self._approval_callback,
            ask_user_callback=self._ask_user_callback,
        )
        self._exposed_count = exporter.export_to(server)

        # Register resources if provided
        if self._resource_registry is not None:
            with contextlib.suppress(Exception):
                self._resource_registry.export_to(server)

        # Register prompts if provided
        if self._prompt_registry is not None:
            with contextlib.suppress(Exception):
                self._prompt_registry.export_to(server)

        # Wire sampling handler if provided
        if self._sampling_handler is not None:
            with contextlib.suppress(Exception):
                self._sampling_handler.register_on(server)

        # The auth middleware below must land on this app, the one that is served.
        app = streamable_http_app(server, host=self._config.host, path=self._config.path)

        # Auth that is configured but can't be wired must stop the server, never leave it open.
        try:
            if self._wire_auth(app):
                # Starlette builds the middleware lazily on the first request; build it now so a
                # middleware that can't be constructed fails here rather than after we report success.
                app.middleware_stack = app.build_middleware_stack()
        except Exception as e:
            await self._fail_auth_wiring(e)

        self._serve_task = asyncio.create_task(
            uvicorn_server(
                app,
                host=self._config.host,
                port=self._config.port,
                log_level=server.settings.log_level.lower(),
            ).serve(),
            name="pincer-mcp-server",
        )

        logger.info(
            "MCP server started at %s (%d tool(s) exposed)",
            self.endpoint,
            self._exposed_count,
        )
        await self._audit_connect(success=True)

    def _wire_auth(self, app: Starlette) -> bool:
        """Add the configured auth to *app*: OAuth 2.1 if enabled, else the legacy provider.

        Returns False when no auth is configured.
        """
        auth_cfg = self._config.checked_auth()
        if auth_cfg is not None and auth_cfg.enabled:
            self._wire_oauth(app, auth_cfg)
            return True
        if self._auth_provider:
            self._wire_legacy_auth(app, self._auth_provider)
            return True
        return False

    def _wire_oauth(self, app: Starlette, auth_cfg: AuthServerConfig) -> None:
        """Mount the OAuth 2.1 endpoints on *app* and require a bearer token on every other request."""
        from pathlib import Path

        from pincer.mcp.auth import ClientRegistry, MCPAuthMiddleware, TokenService, mount_oauth_endpoints

        resource_uri = self.endpoint
        issuer = f"http://{self._config.host}:{self._config.port}"
        token_svc = TokenService(
            issuer=issuer,
            signing_key_path=Path.home() / ".pincer" / "mcp_signing_key.pem",
            access_lifetime=auth_cfg.token_lifetime,
            refresh_lifetime=auth_cfg.refresh_token_lifetime,
        )
        client_reg = ClientRegistry(
            static_clients=auth_cfg.static_clients,
            dcr_enabled=auth_cfg.dcr_enabled,
            max_clients=auth_cfg.dcr_max_clients,
        )
        mount_oauth_endpoints(app, token_svc, client_reg, None, resource_uri=resource_uri, issuer=issuer)
        app.add_middleware(
            MCPAuthMiddleware,
            token_service=token_svc,
            resource_uri=resource_uri,
            issuer=issuer,
            localhost_bypass=auth_cfg.localhost_bypass,
        )
        logger.info("OAuth 2.1 enabled on MCP server (issuer=%s)", issuer)

    @staticmethod
    def _wire_legacy_auth(app: Starlette, auth_prov: MCPAuthProvider) -> None:
        """Legacy HS256 auth (backward compat): require a token from the old MCPAuthProvider API."""
        from starlette.middleware.base import BaseHTTPMiddleware
        from starlette.responses import JSONResponse

        class _LegacyMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request: Any, call_next: Any) -> Any:
                if auth_prov.is_localhost(request.client.host if request.client else ""):
                    return await call_next(request)
                if request.url.path == "/oauth/token" and request.method == "POST":
                    form = await request.form()
                    token = auth_prov.issue_token(
                        str(form.get("client_id", "")),
                        str(form.get("client_secret", "")),
                    )
                    if token:
                        return JSONResponse({"access_token": token, "token_type": "Bearer"})
                    return JSONResponse({"error": "invalid_client"}, status_code=401)
                auth_hdr = request.headers.get("Authorization", "")
                if not auth_hdr.startswith("Bearer "):
                    return JSONResponse({"error": "unauthorized"}, status_code=401)
                if not auth_prov.validate_token(auth_hdr[7:]):
                    return JSONResponse({"error": "invalid_token"}, status_code=401)
                return await call_next(request)

        app.add_middleware(_LegacyMiddleware)

    async def _fail_auth_wiring(self, error: Exception) -> NoReturn:
        """Auth was configured but couldn't be wired: refuse to serve rather than serve without it."""
        logger.error("MCP server auth setup failed; not serving: %s", error)
        self._mcp_server = None
        await self._audit_connect(success=False)
        raise RuntimeError(f"MCP server auth setup failed; refusing to serve without auth: {error}") from error

    async def _audit_connect(self, *, success: bool) -> None:
        if self._audit_logger:
            with contextlib.suppress(Exception):
                await self._audit_logger.log_connect("mcp_server_export", success=success)

    async def stop(self) -> None:
        """Cancel the background server task and clean up."""
        if self._serve_task:
            self._serve_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._serve_task
            self._serve_task = None

        if self._audit_logger:
            with contextlib.suppress(Exception):
                await self._audit_logger.log_disconnect("mcp_server_export")

        logger.info("MCP server stopped")

    # ── Properties ────────────────────────────────────────────────────────────

    @property
    def running(self) -> bool:
        """True if the background server task is alive."""
        return self._serve_task is not None and not self._serve_task.done()

    @property
    def endpoint(self) -> str:
        """Full URL of the MCP endpoint."""
        return f"http://{self._config.host}:{self._config.port}{self._config.path}"

    @property
    def exposed_tool_count(self) -> int:
        """Number of tools registered (excluding pincer_ask_user)."""
        return self._exposed_count
