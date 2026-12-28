"""Standalone Slack MCP server.

Can run in two modes:
  - stdio  (for Claude Desktop / MCP clients that spawn a subprocess)
  - http   (for network-accessible MCP endpoints, e.g. pincer mcp list)

Usage::

    python -m pincer.integrations.slack.server stdio
    python -m pincer.integrations.slack.server http --port 18910

This server cannot ask anyone for approval, so by default it leaves out the tools that
need it (posting, uploading, deleting, …) and ``slack__download_file``, which writes to
any local path. The default is not read-only: tools that change Slack but need no
approval stay (reactions, marking a channel read, opening DMs, completing reminders).
``--allow-unapproved-writes`` serves the left-out tools too: every client that can reach
the server can then use them, and HTTP mode has no authentication.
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

# Not registered as needing approval, but it writes a file to a path the caller chooses.
_WRITES_LOCAL_FILES = frozenset({"slack__download_file"})


def _build_server(*, allow_unapproved_writes: bool = False) -> MCPServer:
    """Build an MCPServer with the Slack tools that need no approval and write no local files.

    Args:
        allow_unapproved_writes: Also serve the tools that need approval or write local
            files. They run without anyone being asked.
    """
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

    server = MCPServer("Pincer Slack")

    served = withheld = 0
    for name, tool_def in registry._tools.items():
        if not allow_unapproved_writes and (tool_def.require_approval or name in _WRITES_LOCAL_FILES):
            withheld += 1
            continue
        try:
            _register_tool(server, name, tool_def)
            served += 1
        except InvalidToolSchema as exc:
            logger.error("Slack MCP server: skipping tool '%s': %s", name, exc)

    logger.info("Slack MCP server: %d of %d tools registered", served, count)
    if withheld:
        logger.warning(
            "Slack MCP server: left out %d tools that need approval or write local files; "
            "--allow-unapproved-writes serves them",
            withheld,
        )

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
        *,
        allow_unapproved_writes: bool = False,
    ) -> None:
        self._host = host
        self._port = port
        self._path = path
        self._allow_unapproved_writes = allow_unapproved_writes
        self._task: asyncio.Task[None] | None = None

    @property
    def endpoint(self) -> str:
        return f"http://{self._host}:{self._port}{self._path}"

    async def start(self) -> None:
        """Build and start the MCP HTTP server."""
        from pincer.mcp.serving import streamable_http_app, uvicorn_server

        mcp_server = _build_server(allow_unapproved_writes=self._allow_unapproved_writes)
        app = streamable_http_app(mcp_server, host=self._host, path=self._path)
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
    parser.add_argument(
        "--allow-unapproved-writes",
        action="store_true",
        help="also serve tools that need approval or write local files; they run without asking for approval",
    )
    args = parser.parse_args()

    if args.mode == "stdio":
        asyncio.run(_build_server(allow_unapproved_writes=args.allow_unapproved_writes).run_stdio_async())
    else:
        server = SlackMCPServer(host=args.host, port=args.port, allow_unapproved_writes=args.allow_unapproved_writes)

        async def _serve() -> None:
            await server.start()
            print(f"Slack MCP server running at {server.endpoint}")
            with contextlib.suppress(KeyboardInterrupt):
                await asyncio.sleep(float("inf"))

        asyncio.run(_serve())


if __name__ == "__main__":
    main()
