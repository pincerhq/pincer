"""`pincer run` starting the MCP server: a server that fails to start is never handed to the agent."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from pincer.cli import run as run_module


class _Run:
    """One `_start_mcp_server` call with `[mcp.server]` enabled or not and a given server object."""

    def __init__(self, mcp_server: MagicMock, *, enabled: bool = True) -> None:
        self.agent = SimpleNamespace(_ask_user_callback=None)
        self.arm_stop = MagicMock()
        self.console = MagicMock()
        self.server_cls = MagicMock(return_value=mcp_server)
        server_cfg = MagicMock(enabled=enabled)
        server_cfg.checked_approver.return_value = None
        self._config = SimpleNamespace(server=server_cfg)

    async def __call__(self) -> None:
        approvals = MagicMock(check_approver=AsyncMock())
        with (
            patch("pincer.mcp.load_mcp_config", return_value=self._config),
            patch("pincer.mcp.config._pincer_config_vars", return_value={}),
            patch("pincer.mcp.PincerMCPServer", self.server_cls),
            patch.object(run_module, "console", self.console),
        ):
            await run_module._start_mcp_server(MagicMock(), self.agent, MagicMock(), approvals, False, self.arm_stop)

    @property
    def printed(self) -> str:
        return " ".join(str(call.args[0]) for call in self.console.print.call_args_list)


async def test_a_server_that_fails_to_start_is_not_given_to_the_agent() -> None:
    run = _Run(MagicMock(start=AsyncMock(side_effect=RuntimeError("auth setup failed"))))

    await run()

    assert not hasattr(run.agent, "mcp_server")
    run.arm_stop.assert_not_called()
    assert "[red]MCP server not started: auth setup failed[/red]" in run.printed


async def test_a_started_server_is_given_to_the_agent_and_stopped_on_shutdown() -> None:
    mcp_server = MagicMock(start=AsyncMock(), endpoint="http://127.0.0.1:18800/mcp", exposed_tool_count=3)
    run = _Run(mcp_server)

    await run()

    assert run.agent.mcp_server is mcp_server
    run.arm_stop.assert_called_once_with(mcp_server.stop)
    assert "MCP server started at http://127.0.0.1:18800/mcp (3 tool(s))" in run.printed


async def test_a_disabled_server_is_not_built() -> None:
    run = _Run(MagicMock(), enabled=False)

    await run()

    run.server_cls.assert_not_called()
    assert not hasattr(run.agent, "mcp_server")
    run.console.print.assert_not_called()
