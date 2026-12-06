"""Smoke test: the server still lists and serves its tools on the locked fastmcp.

Catches fastmcp API drift (e.g. a major bump) that a version change alone would hide.
"""

from __future__ import annotations

import json

import pomodoro_server
from fastmcp import Client

EXPECTED_TOOLS = {
    "pomodoro_amend",
    "pomodoro_break",
    "pomodoro_cancel",
    "pomodoro_finish",
    "pomodoro_history",
    "pomodoro_pause",
    "pomodoro_repeat",
    "pomodoro_resume",
    "pomodoro_settings",
    "pomodoro_start",
    "pomodoro_status",
}


async def test_lists_every_tool_and_answers_a_call() -> None:
    async with Client(pomodoro_server.mcp) as client:
        tools = await client.list_tools()
        assert {t.name for t in tools} == EXPECTED_TOOLS

        result = await client.call_tool("pomodoro_status", {})
        assert result.is_error is False
        assert json.loads(result.content[0].text)["status"] in {"idle", "active"}
