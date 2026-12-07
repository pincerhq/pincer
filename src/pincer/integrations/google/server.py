"""
Google Workspace MCP server.

Registers the Google Workspace tools the token covers on an ``MCPServer``.
Can run in two modes:

  - stdio (for Claude Desktop / MCP clients that spawn a subprocess):
        python -m pincer.integrations.google.server stdio

  - HTTP (for network-accessible MCP endpoints):
        python -m pincer.integrations.google.server http --port 18900

The server can also be embedded in a larger application::

    from pincer.integrations.google.server import GoogleWorkspaceMCPServer
    server = GoogleWorkspaceMCPServer(auth)
    await server.start()
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from pincer.mcp.schema_tool import InvalidToolSchema, add_schema_tool

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from mcp.server.mcpserver import MCPServer

    from pincer.integrations.google.auth import GoogleAuth

logger = logging.getLogger(__name__)


def _build_server(auth: GoogleAuth) -> MCPServer:
    """Build an MCPServer instance with the Google Workspace tools for ``auth.services``."""
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError as exc:
        raise RuntimeError("mcp package required: uv pip install 'pincer-agent[mcp]'") from exc

    from pincer.integrations.google.service_factory import GoogleServiceFactory
    from pincer.tools.registry import ToolRegistry

    factory = GoogleServiceFactory(auth)
    registry = ToolRegistry()

    from pincer.integrations.google import register_all_tools

    count = register_all_tools(registry, factory)

    server = MCPServer("Pincer Google Workspace")

    # Wrap each registered tool as an MCP tool advertising the registry's JSON Schema;
    # a tool whose schema cannot be served is skipped, as `PincerToolExporter` does.
    served = 0
    for name in registry.list_tools():
        tool_def = registry.get(name)
        if tool_def is None:  # pragma: no cover — listed just above
            continue
        try:
            served += add_schema_tool(server, _call_and_report(name, tool_def.handler), name=name, tool=tool_def)
        except InvalidToolSchema as exc:
            logger.error("Google Workspace MCP server: skipping tool '%s': %s", name, exc)

    logger.info("Google Workspace MCP server: %d of %d tools registered", served, count)
    return server


def _call_and_report(tool_name: str, handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[str]]:
    """Wrap *handler* so a failure reaches the MCP client as ``Error: …`` text."""

    async def _tool(**kwargs: Any) -> str:
        try:
            return str(await handler(**kwargs))
        except Exception as exc:
            logger.error("Tool %s failed: %s", tool_name, exc)
            return f"Error: {exc}"

    return _tool


async def _serve_http(server: MCPServer, *, host: str, port: int, path: str) -> None:
    from pincer.mcp.serving import streamable_http_app, uvicorn_server

    app = streamable_http_app(server, host=host, path=path)
    await uvicorn_server(app, host=host, port=port, log_level=server.settings.log_level.lower()).serve()


class GoogleWorkspaceMCPServer:
    """Manages the lifecycle of a standalone Google Workspace MCP server."""

    def __init__(
        self,
        auth: GoogleAuth,
        host: str = "127.0.0.1",
        port: int = 18900,
        path: str = "/mcp",
    ) -> None:
        self._auth = auth
        self._host = host
        self._port = port
        self._path = path
        self._serve_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Build and start the HTTP server in a background task."""
        self._serve_task = asyncio.create_task(
            _serve_http(_build_server(self._auth), host=self._host, port=self._port, path=self._path),
            name="pincer-google-mcp-server",
        )
        logger.info("Google Workspace MCP server started at %s", self.endpoint)

    async def stop(self) -> None:
        if self._serve_task:
            self._serve_task.cancel()
            import contextlib

            with contextlib.suppress(asyncio.CancelledError):
                await self._serve_task
            self._serve_task = None
        logger.info("Google Workspace MCP server stopped")

    @property
    def running(self) -> bool:
        return self._serve_task is not None and not self._serve_task.done()

    @property
    def endpoint(self) -> str:
        return f"http://{self._host}:{self._port}{self._path}"


def _resolve_server_auth() -> GoogleAuth:
    """Auth for the standalone server, limited to the services the token covers.

    Uses the same resolution as the agent (``get_google_factory``), so a
    calendar-only or Meet-less token serves the tools it can instead of every
    call failing the scope check. Exits when no usable token is configured.
    """
    import sys

    from pincer.integrations.google import get_google_factory

    factory = get_google_factory()
    if factory is None:
        print(
            "Google Workspace is not configured, disabled, or the token covers none of the "
            "configured services. Run 'pincer google setup' (or set PINCER_GOOGLE_TOKEN_JSON).",
            file=sys.stderr,
        )
        raise SystemExit(1)
    return factory.auth


def main() -> None:
    """CLI entry point: ``python -m pincer.integrations.google.server [stdio|http]``."""
    import argparse

    parser = argparse.ArgumentParser(description="Google Workspace MCP Server")
    parser.add_argument("mode", choices=["stdio", "http"], default="stdio", nargs="?")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18900)
    parser.add_argument("--path", default="/mcp")
    args = parser.parse_args()

    server = _build_server(_resolve_server_auth())

    if args.mode == "stdio":
        asyncio.run(server.run_stdio_async())
    else:
        asyncio.run(_serve_http(server, host=args.host, port=args.port, path=args.path))


if __name__ == "__main__":
    main()
