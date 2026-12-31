"""Tests for web search provider selection and fallback."""

from __future__ import annotations

import importlib
import json
from typing import TYPE_CHECKING, Any

import httpx
import pytest

if TYPE_CHECKING:
    from types import ModuleType


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    module = importlib.import_module("websearch_server")
    monkeypatch.setattr(module, "API_KEY", "tavily-key")
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.delenv("WEB_SEARCH_PROVIDER", raising=False)

    async def tavily(query: str, num_results: int) -> dict[str, Any]:
        return {"answer": "tavily", "results": []}

    async def ddg(query: str, num_results: int) -> dict[str, Any]:
        return {"answer": "ddg", "results": []}

    monkeypatch.setattr(module, "_search_tavily", tavily)
    monkeypatch.setattr(module, "_search_duckduckgo", ddg)
    return module


def mock_http(monkeypatch: pytest.MonkeyPatch, status: int, body: Any, requests: list[httpx.Request]) -> None:
    original = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json=body)

    def factory(*, timeout: float) -> httpx.AsyncClient:
        assert timeout == 15.0
        return original(timeout=timeout, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", factory)


async def run(server: ModuleType) -> dict[str, Any]:
    tool = server.search
    fn = getattr(tool, "fn", tool)
    result: dict[str, Any] = json.loads(await fn(server.SearchInput(query="test", num_results=3)))
    return result


async def test_keenable_is_first(server: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[httpx.Request] = []
    body = {"results": [{"title": "Title", "url": "https://example.com", "snippet": "Text"}]}
    mock_http(monkeypatch, 200, body, requests)
    monkeypatch.setenv("KEENABLE_API_KEY", "keenable-key")
    assert await run(server) == {
        "answer": None,
        "results": [{"title": "Title", "url": "https://example.com", "snippet": "Text"}],
    }
    request = requests[0]
    assert str(request.url) == "https://api.keenable.ai/v1/search"
    assert request.method == "POST"
    assert request.headers["X-API-Key"] == "keenable-key"
    assert json.loads(request.content)["max_results"] == 3
    assert request.extensions["timeout"]["read"] == 15.0


@pytest.mark.parametrize(
    ("key", "provider", "tavily", "expected"),
    [
        ("", "", "tavily-key", "tavily"),
        ("keenable-key", "tavily", "tavily-key", "tavily"),
        ("${KEENABLE_API_KEY}", "", "tavily-key", "tavily"),
        ("", "", "", "ddg"),
    ],
)
async def test_existing_providers(
    server: ModuleType, monkeypatch: pytest.MonkeyPatch, key: str, provider: str, tavily: str, expected: str
) -> None:
    requests: list[httpx.Request] = []
    mock_http(monkeypatch, 200, {"results": []}, requests)
    monkeypatch.setenv("KEENABLE_API_KEY", key)
    monkeypatch.setenv("WEB_SEARCH_PROVIDER", provider)
    monkeypatch.setattr(server, "API_KEY", tavily)
    assert (await run(server))["answer"] == expected
    assert not requests


@pytest.mark.parametrize(("status", "body"), [(401, {"error": "unauthorized"}), (200, {})])
@pytest.mark.parametrize(("tavily", "expected"), [("tavily-key", "tavily"), ("", "ddg")])
async def test_keenable_failure_falls_back(
    server: ModuleType, monkeypatch: pytest.MonkeyPatch, status: int, body: Any, tavily: str, expected: str
) -> None:
    requests: list[httpx.Request] = []
    mock_http(monkeypatch, status, body, requests)
    monkeypatch.setenv("KEENABLE_API_KEY", "keenable-key")
    monkeypatch.setattr(server, "API_KEY", tavily)
    assert (await run(server))["answer"] == expected
    assert len(requests) == 1
