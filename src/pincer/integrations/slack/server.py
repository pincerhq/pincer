"""Standalone Slack MCP server.

Can run in two modes:
  - stdio  (for Claude Desktop / MCP clients that spawn a subprocess)
  - http   (for network-accessible MCP endpoints, e.g. pincer mcp list)

Usage::

    python -m pincer.integrations.slack.server stdio
    python -m pincer.integrations.slack.server http --port 18910
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any

from pincer.mcp.schema_tool import InvalidToolSchema, add_schema_tool

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

    from pincer.tools.registry import ToolDef

logger = logging.getLogger(__name__)

_DEFAULT_PORT = 18910
_DEFAULT_PATH = "/slack/mcp"


def _build_server() -> MCPServer:
    """Build an MCPServer instance with all 71 Slack tools registered."""
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError as exc:
        raise RuntimeError("mcp package not installed. Run: uv pip install 'pincer-agent[mcp]'") from exc

    from pincer.integrations.slack import get_slack_client, register_all_tools
    from pincer.tools.registry import ToolRegistry

    client = get_slack_client()
    if client is None:
        raise RuntimeError("Slack tokens not configured. Run: pincer slack setup")

    registry = ToolRegistry()
    count = register_all_tools(registry, client)
    logger.info("Slack MCP server: %d tools registered", count)

    server = MCPServer("Pincer Slack")

    for name, tool_def in registry._tools.items():
        try:
            _register_tool(server, name, tool_def)
        except InvalidToolSchema as exc:
            logger.error("Slack MCP server: skipping tool '%s': %s", name, exc)

    return server


def _register_tool(server: MCPServer, name: str, tool_def: ToolDef) -> None:
    """Serve a ToolRegistry entry as an MCP tool advertising its JSON Schema."""
    handler = tool_def.handler

    async def _tool(**kwargs: Any) -> str:
        try:
            result = await handler(**kwargs)
            return str(result)
        except Exception as exc:
            return f"Error: {exc}"

    add_schema_tool(server, _tool, name=name, tool=tool_def)


class SlackMCPServer:
    """Lifecycle manager for the standalone Slack MCP HTTP server."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = _DEFAULT_PORT,
        path: str = _DEFAULT_PATH,
    ) -> None:
        self._host = host
        self._port = port
        self._path = path
        self._task: asyncio.Task[None] | None = None

    @property
    def endpoint(self) -> str:
        return f"http://{self._host}:{self._port}{self._path}"

    async def start(self) -> None:
        """Build and start the MCP HTTP server."""
        from pincer.mcp.serving import streamable_http_app, uvicorn_server

        app = streamable_http_app(_build_server(), host=self._host, path=self._path)
        self._task = asyncio.create_task(
            uvicorn_server(app, host=self._host, port=self._port, log_level="warning").serve()
        )
        logger.info("Slack MCP server started at %s", self.endpoint)

    async def stop(self) -> None:
        if self._task:
            import contextlib

            task = self._task
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(task)
            self._task = None


def main() -> None:
    """Entry point for running the server from the command line."""
    import argparse

    parser = argparse.ArgumentParser(description="Pincer Slack MCP server")
    parser.add_argument("mode", choices=["stdio", "http"], default="stdio", nargs="?")
    parser.add_argument("--port", type=int, default=_DEFAULT_PORT)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    if args.mode == "stdio":
        asyncio.run(_build_server().run_stdio_async())
    else:
        server = SlackMCPServer(host=args.host, port=args.port)

        async def _serve() -> None:
            await server.start()
            print(f"Slack MCP server running at {server.endpoint}")
            with contextlib.suppress(KeyboardInterrupt):
                await asyncio.sleep(float("inf"))

        asyncio.run(_serve())


if __name__ == "__main__":
    main()
