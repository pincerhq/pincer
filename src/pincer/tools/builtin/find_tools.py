"""``find_tools`` — the way back to a tool the turn's selection left out (issue #490).

With tool selection on (``tools.selection``), a turn sends only some of the registered tools. When a task needs
one that was not sent, the model calls ``find_tools`` with a short description of the task; the best matches in
the tool index, with their companions, are reported, and the agent sends them from the model's next step on
(``found_tools`` reads them back out of the result).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pincer.exceptions import ToolReportedError

if TYPE_CHECKING:
    from pincer.tools.registry import ToolRegistry
    from pincer.tools.selection import ToolSelector

TOOL_NAME = "find_tools"

#: Tool context key: the names of the tools this turn may send (a scheduled run's allowed tools). A turn without
#: it may send any registered tool.
POOL_CONTEXT_KEY = "tool_pool"

# The result format, written by the tool and read back by `found_tools`: this line, then one "- <name>" per tool
_FOUND_HEADER = "Tools matching the request, available from your next step:"

DESCRIPTION = (
    "Find tools you need but do not have. Only some of the available tools are sent each turn; if a task "
    "needs one you do not see (e.g. reading or editing an existing Google Doc, searching Drive), call "
    "this with a short English description of the task. The matching tools are added from your next step "
    "on. Do not tell the user a capability is missing before trying this."
)

#: System prompt hint, added when the tool is sent
HINT = (
    "Only some of your tools are sent each turn. If a task needs a tool you do not have, call find_tools "
    "with a short description of the task before telling the user you cannot do it."
)


def found_tools(content: str) -> list[str]:
    """The tool names a `find_tools` result reported, else [] (nothing found, or another tool's text)."""
    first, _, rest = content.partition("\n")
    if first != _FOUND_HEADER:
        return []
    return [line[2:] for line in rest.splitlines() if line.startswith("- ")]


def register_find_tools(registry: ToolRegistry, selector: ToolSelector) -> None:
    """Register `find_tools` on `registry`, searching with `selector`."""

    async def find_tools(query: str, context: dict[str, Any] | None = None) -> str:
        schemas = registry.get_schemas()
        pool = (context or {}).get(POOL_CONTEXT_KEY)
        if pool is not None:  # only what this turn may send, so every tool reported is sent
            allowed = set(pool)
            schemas = [s for s in schemas if s["name"] in allowed]
        if not selector.applies(schemas):
            return "Every tool is already available: none is held back, so there is nothing to find."
        try:
            names = await selector.search(schemas, query)
        except RuntimeError as e:
            # A tool error, so repeated failures count toward the agent's consecutive-error stop
            raise ToolReportedError(f"tool search is unavailable right now ({e})") from None
        names = [n for n in names if n != TOOL_NAME]
        if not names:
            return "No tool matches that request."
        return "\n".join([_FOUND_HEADER, *(f"- {n}" for n in names)])

    registry.register(
        name=TOOL_NAME,
        description=DESCRIPTION,
        handler=find_tools,
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "What the tool should do, e.g. 'read the text of an existing Google Doc'",
                }
            },
            "required": ["query"],
        },
    )
