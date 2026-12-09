"""A fake memory MCP server for tool-selection tests: its tool index ranks by the turn's words, and it owns
the tools in ``memory_tools`` (which the selector always sends)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

TOOLS = [f"t{i}" for i in range(10)]
# What the tool index ranks first for each turn's words
RANKING = {"alpha": ["t5", "t6"], "beta": ["t8", "t2"], "gamma": ["t9", "t3"]}


class Index:
    """The memory server's tool index (tool_index_sync / tool_index_search), ranking by the turn's words."""

    def __init__(self) -> None:
        self.tools = [SimpleNamespace(name=n) for n in ("tool_index_sync", "tool_index_search")]
        self.version = ""

    async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name == "tool_index_sync":
            self.version = args["version"]
            data: dict[str, Any] = {"version": self.version, "added": len(args["tools"])}
        else:
            found = [(args["query"].find(word), r) for word, r in RANKING.items() if word in args["query"]]
            ranking = min(found)[1] if found else []  # the word that comes first in the query
            data = {"stale": False, "results": [{"name": n, "distance": 0.1} for n in ranking]}
        return SimpleNamespace(structured_content=data, is_error=False, content=[])


class Manager:
    def __init__(self, memory_tools: list[str] | None = None) -> None:
        self.index = Index()
        self.memory_tools = memory_tools or []

    async def get_session(self, name: str) -> Index:
        return self.index

    def tool_names(self, name: str) -> list[str]:
        return self.memory_tools

    def has_tool(self, server: str, tool: str) -> bool:
        return any(t.name == tool for t in self.index.tools)
