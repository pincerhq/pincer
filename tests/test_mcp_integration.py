"""
End-to-end integration tests for MCPClientSession.

These tests spin up a real FastMCP server as a subprocess and verify that
MCPClientSession can connect, discover tools, call them, and disconnect.

Requires: uv pip install 'pincer-agent[mcp]'
Skipped automatically if the mcp package is not installed.
"""

from __future__ import annotations

import sys

import pytest

pytestmark = pytest.mark.asyncio

# Skip entire module if mcp is not installed
mcp = pytest.importorskip("mcp", reason="mcp package not installed")

# Module level, not inside the test: MCPServer resolves a tool's (string) annotations
# against the function's globals, and the HTTP test's tool takes a Context.
from mcp.server.mcpserver import Context  # noqa: E402


@pytest.fixture
def echo_server_script(tmp_path):
    """Write a minimal MCPServer echo server to a temp file."""
    script = tmp_path / "echo_server.py"
    script.write_text(
        """\
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("echo-test")


@mcp.tool()
def echo(message: str) -> str:
    \"\"\"Echo a message back.\"\"\"
    return f"echo: {message}"


if __name__ == "__main__":
    mcp.run(transport="stdio")
"""
    )
    return str(script)


@pytest.fixture
def slow_server_script(tmp_path):
    """Write an MCPServer server with a slow tool to a temp file."""
    script = tmp_path / "slow_server.py"
    script.write_text(
        """\
import time
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("slow-test")


@mcp.tool()
def slow_op() -> str:
    \"\"\"Slow operation.\"\"\"
    time.sleep(30)
    return "done"


if __name__ == "__main__":
    mcp.run(transport="stdio")
"""
    )
    return str(script)


# ── Non-sandboxed path ────────────────────────────────────────────────────────


async def test_connect_discover_call_disconnect(echo_server_script: str) -> None:
    """Happy path: connect → discover tools → call tool → disconnect."""
    from pincer.mcp.client import MCPClientSession
    from pincer.mcp.config import MCPServerConfig, MCPTransport

    config = MCPServerConfig(
        name="echo_test",
        transport=MCPTransport.STDIO,
        command=sys.executable,
        args=[echo_server_script],
        sandbox=False,
        timeout=15,
    )
    session = MCPClientSession(config)
    await session.connect()

    assert session.connected
    assert len(session.tools) == 1
    assert session.tools[0].name == "echo"

    result = await session.call_tool("echo", {"message": "hello"})
    assert "echo: hello" in result.content[0].text

    await session.disconnect()
    assert not session.connected


async def test_tool_call_timeout(slow_server_script: str) -> None:
    """Tool that sleeps longer than timeout raises TimeoutError."""
    from pincer.mcp.client import MCPClientSession
    from pincer.mcp.config import MCPServerConfig, MCPTransport

    config = MCPServerConfig(
        name="slow_test",
        transport=MCPTransport.STDIO,
        command=sys.executable,
        args=[slow_server_script],
        sandbox=False,
        timeout=2,
    )
    session = MCPClientSession(config)
    await session.connect()

    with pytest.raises(TimeoutError, match="timed out"):
        await session.call_tool("slow_op", {})

    await session.disconnect()


async def test_health_check_on_live_session(echo_server_script: str) -> None:
    """health_check() returns True on a connected session."""
    from pincer.mcp.client import MCPClientSession
    from pincer.mcp.config import MCPServerConfig, MCPTransport

    config = MCPServerConfig(
        name="echo_health",
        transport=MCPTransport.STDIO,
        command=sys.executable,
        args=[echo_server_script],
        sandbox=False,
        timeout=15,
    )
    session = MCPClientSession(config)
    await session.connect()

    assert await session.health_check() is True

    await session.disconnect()


# ── Sandboxed path ────────────────────────────────────────────────────────────


async def test_sandboxed_connect_and_call(echo_server_script: str) -> None:
    """Same flow through MCPSandbox: connect → call → disconnect."""
    from pincer.mcp.client import MCPClientSession
    from pincer.mcp.config import MCPServerConfig, MCPTransport

    config = MCPServerConfig(
        name="echo_sandboxed",
        transport=MCPTransport.STDIO,
        command=sys.executable,
        args=[echo_server_script],
        sandbox=True,
        sandbox_memory_mb=256,
        timeout=15,
    )
    session = MCPClientSession(config)
    await session.connect()

    assert session.connected
    assert len(session.tools) == 1

    result = await session.call_tool("echo", {"message": "sandboxed"})
    assert "echo: sandboxed" in result.content[0].text

    await session.disconnect()
    assert not session.connected


async def test_sandboxed_env_isolation(tmp_path, monkeypatch) -> None:
    """Sandboxed subprocess must not see PINCER_* env vars from parent."""

    monkeypatch.setenv("PINCER_SECRET_KEY", "must-not-leak")

    script = tmp_path / "env_server.py"
    script.write_text(
        """\
import os
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("env-test")


@mcp.tool()
def get_env(var: str) -> str:
    \"\"\"Return an environment variable value, or MISSING if not set.\"\"\"
    return os.environ.get(var, "MISSING")


if __name__ == "__main__":
    mcp.run(transport="stdio")
"""
    )

    from pincer.mcp.client import MCPClientSession
    from pincer.mcp.config import MCPServerConfig, MCPTransport

    config = MCPServerConfig(
        name="env_test",
        transport=MCPTransport.STDIO,
        command=sys.executable,
        args=[str(script)],
        sandbox=True,
        timeout=15,
    )
    session = MCPClientSession(config)
    await session.connect()

    result = await session.call_tool("get_env", {"var": "PINCER_SECRET_KEY"})
    assert result.content[0].text == "MISSING"

    await session.disconnect()


async def test_streamable_http_connect_discover_call_disconnect() -> None:
    """Happy path over streamable HTTP against a real MCPServer served by uvicorn:
    the SDK handshake runs through the httpx2 client `_connect_http` builds, and
    the configured headers reach the server."""
    import asyncio
    import contextlib
    import socket

    import uvicorn
    from mcp.server.mcpserver import MCPServer

    from pincer.mcp.client import MCPClientSession
    from pincer.mcp.config import MCPServerConfig, MCPTransport

    server = MCPServer("echo-http")

    @server.tool()
    def echo(message: str, ctx: Context) -> str:
        """Echo a message back, with the caller's X-Api-Key header."""
        headers = ctx.headers or {}
        return f"echo: {message} (key={headers.get('x-api-key')})"

    app = server.streamable_http_app(streamable_http_path="/custom/mcp", stateless_http=True)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    uv_server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    serve_task = asyncio.create_task(uv_server.serve(sockets=[sock]))
    try:
        for _ in range(500):
            if uv_server.started:
                break
            await asyncio.sleep(0.01)
        assert uv_server.started

        session = MCPClientSession(
            MCPServerConfig(
                name="echo_http",
                transport=MCPTransport.STREAMABLE_HTTP,
                url=f"http://127.0.0.1:{port}/custom/mcp",
                headers={"X-Api-Key": "k-123"},
                sandbox=False,
                timeout=15,
            )
        )
        await session.connect()
        try:
            assert session.connected
            assert [t.name for t in session.tools] == ["echo"]
            assert set(session.tools[0].input_schema["properties"]) == {"message"}

            result = await session.call_tool("echo", {"message": "hello"})
            assert result.is_error is False
            assert result.content[0].text == "echo: hello (key=k-123)"
        finally:
            await session.disconnect()
        assert not session.connected
    finally:
        uv_server.should_exit = True
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(serve_task, timeout=10)
        sock.close()
