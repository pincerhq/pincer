"""Smoke test: every server still lists and serves its tools on the locked fastmcp.

Catches fastmcp API drift (e.g. a major bump) that a version change alone would hide.
No test reaches the network: the call goes to a tool that fails before any request
when no API key is set.
"""

from __future__ import annotations

import importlib

import pytest
from fastmcp import Client

EXPECTED_TOOLS = {
    "newsapi_server": {"list_sources", "search_everything", "top_headlines"},
    "openweathermap_server": {"get_current_weather", "get_forecast", "get_weather_by_coords"},
    "stock_price_server": {"get_crypto_price", "get_stock_price"},
    "summarize_server": {"get_youtube_transcript", "summarize_url"},
    "translate_server": {"list_languages", "translate_text"},
    "websearch_server": {"search"},
}


@pytest.mark.parametrize("module_name", sorted(EXPECTED_TOOLS))
async def test_server_lists_its_tools(module_name: str) -> None:
    server = importlib.import_module(module_name)
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOLS[module_name]


async def test_a_call_reaches_the_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    import openweathermap_server

    monkeypatch.setattr(openweathermap_server, "API_KEY", "")
    async with Client(openweathermap_server.mcp) as client:
        result = await client.call_tool("get_current_weather", {"params": {"city": "Kyiv"}}, raise_on_error=False)
    text = " ".join(getattr(c, "text", "") for c in result.content)
    assert "API_KEY is not set" in text, (result.is_error, text)
