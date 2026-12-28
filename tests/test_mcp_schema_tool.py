"""Tests for pincer.mcp.schema_tool — serving a registry tool's JSON Schema on an MCPServer."""

from __future__ import annotations

import inspect
import json
import logging
from typing import Any

import pytest

pytest.importorskip("mcp", reason="mcp package not installed")

from mcp import Client  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp_fakes import served_text  # noqa: E402

from pincer.mcp.schema_tool import InvalidToolSchema, add_schema_tool  # noqa: E402
from pincer.tools.registry import ToolDef  # noqa: E402


def _tool(schema: dict[str, Any], calls: list[dict[str, Any]] | None = None, name: str = "t") -> ToolDef:
    async def _handler(**kwargs: Any) -> str:
        if calls is not None:
            calls.append(kwargs)
        return json.dumps(kwargs, sort_keys=True)

    return ToolDef(name=name, description=f"Tool {name}", parameters=schema, handler=_handler)


def _served(schema: dict[str, Any]) -> tuple[MCPServer, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    tool = _tool(schema, calls)
    server = MCPServer("test")
    assert add_schema_tool(server, tool.handler, name="t", tool=tool)
    return server, calls


async def _call(server: MCPServer, arguments: dict[str, Any]):
    async with Client(server) as client:
        return await client.call_tool("t", arguments)


# ── SDK contract ──────────────────────────────────────────────────────────────
# add_schema_tool sets private SDK fields. If an mcp release stops reading them,
# these fail first: update src/pincer/mcp/schema_tool.py for the new SDK.

_FIX = "the MCP SDK changed: update src/pincer/mcp/schema_tool.py (add_schema_tool) for it"


async def test_sdk_contract_tools_list_serves_tool_parameters():
    async def plain(x: int) -> str:
        return str(x)

    server = MCPServer("test")
    server.add_tool(plain, name="plain")
    tool = server._tool_manager.get_tool("plain")
    assert tool is not None, f"MCPServer._tool_manager.get_tool no longer finds tools: {_FIX}"
    sentinel = {"type": "object", "properties": {"sentinel": {"type": "string"}}}
    tool.parameters = sentinel

    async with Client(server) as client:
        [listed] = (await client.list_tools()).tools
    assert listed.input_schema == sentinel, f"tools/list no longer serves Tool.parameters: {_FIX}"


async def test_sdk_contract_tools_call_validates_with_fn_metadata_arg_model():
    from pincer.mcp.schema_tool import _passthrough_args

    received: list[dict[str, Any]] = []

    async def plain(**kwargs: Any) -> str:
        received.append(kwargs)
        return "ok"

    plain.__signature__ = inspect.Signature(return_annotation=str)

    server = MCPServer("test")
    server.add_tool(plain, name="plain")
    tool = server._tool_manager.get_tool("plain")
    tool.fn_metadata = tool.fn_metadata.model_copy(update={"arg_model": _passthrough_args()})

    async with Client(server) as client:
        result = await client.call_tool("plain", {"a": 1, "b": [2]})
    assert not result.is_error, f"tools/call no longer validates with fn_metadata.arg_model: {_FIX}"
    assert received == [{"a": 1, "b": [2]}], f"tools/call no longer passes arg_model's dump to the tool: {_FIX}"


# ── Registration ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("schema", "reason"),
    [
        ({}, "type 'object'"),
        ({"properties": {"a": {"type": "string"}}}, "type 'object'"),
        ({"type": "array"}, "type 'object'"),
        ({"type": "object", "properties": {"a": {"type": "no-such-type"}}}, "invalid JSON Schema"),
        ({"type": "object", "properties": {"a": {"$ref": "#/$defs/Nope"}}}, r"'\#/\$defs/Nope' does not resolve"),
        (
            {"type": "object", "properties": {"a": {"$ref": "https://example.invalid/s.json"}}},
            "does not resolve",
        ),
        (
            {"type": "object", "properties": {"a": {"type": "string", "x-mcp-header": "bad name"}}},
            "x-mcp-header",
        ),
    ],
)
def test_a_schema_that_cannot_be_served_is_rejected_before_registering(schema, reason):
    server = MCPServer("test")
    tool = _tool(schema)

    with pytest.raises(InvalidToolSchema, match=reason):
        add_schema_tool(server, tool.handler, name="t", tool=tool)
    assert server._tool_manager.get_tool("t") is None


def test_a_duplicate_name_is_reported_as_a_duplicate_even_with_a_bad_schema(caplog):
    server = MCPServer("test")
    first = _tool({"type": "object", "properties": {"a": {"type": "string"}}})
    assert add_schema_tool(server, first.handler, name="t", tool=first)

    second = _tool({"type": "array"})
    with caplog.at_level(logging.WARNING, logger="pincer.mcp.schema_tool"):
        assert add_schema_tool(server, second.handler, name="t", tool=second) is False
    assert "already registered — keeping the first one" in caplog.text
    assert server._tool_manager.get_tool("t").parameters == first.parameters


async def test_the_served_schema_does_not_follow_later_changes_to_the_registry_copy():
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    tool = _tool(schema)
    server = MCPServer("test")
    add_schema_tool(server, tool.handler, name="t", tool=tool)

    schema["properties"]["a"]["type"] = "integer"

    [listed] = await server.list_tools()
    assert listed.input_schema["properties"]["a"] == {"type": "string"}


# ── Reading arguments ─────────────────────────────────────────────────────────

_SCHEMA = {
    "type": "object",
    "$defs": {"Point": {"type": "object", "properties": {"x": {"type": "integer"}}}},
    "properties": {
        "point": {"$ref": "#/$defs/Point"},
        "tags": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
        "ids": {"type": ["array", "null"]},
        "count": {"type": "integer"},
        "ratio": {"type": "number"},
        "flag": {"type": "boolean"},
        "note": {"type": "string"},
        "name": {"type": "string"},
        "code": {"type": "string", "maxLength": 3},
    },
    "required": ["name"],
}


@pytest.mark.parametrize(
    ("sent", "received"),
    [
        ({"point": '{"x": 1}'}, {"point": {"x": 1}}),  # through a local $ref
        ({"tags": '["a"]'}, {"tags": ["a"]}),  # through anyOf
        ({"ids": "[1, 2]"}, {"ids": [1, 2]}),
        ({"count": "5"}, {"count": 5}),
        ({"ratio": "2.5"}, {"ratio": 2.5}),
        ({"ratio": "3"}, {"ratio": 3}),
        ({"flag": "True"}, {"flag": True}),
        ({"note": None}, {}),  # null for an optional string counts as omitted
        ({"tags": None}, {"tags": None}),  # ...but is kept where null is allowed
        ({"note": "5"}, {"note": "5"}),  # text stays text where text is taken
    ],
)
async def test_arguments_are_read_like_the_sdk_reads_its_own_tools(sent, received):
    server, calls = _served(_SCHEMA)

    result = await _call(server, {"name": "n", **sent})

    assert not result.is_error, served_text(result)
    assert calls == [{"name": "n", **received}]


@pytest.mark.parametrize(
    ("sent", "message"),
    [
        ({}, "arguments: 'name' is a required property"),
        ({"name": None}, "name: expected string"),
        ({"name": "n", "count": "five"}, "count: expected integer"),
        ({"name": "n", "point": '{"x": "one"}'}, "point/x: expected integer"),
        ({"name": "n", "tags": "x" * 20_000}, "tags: expected array or null"),
        ({"name": "n", "code": "x" * 20_000}, "code: the value is too long"),
        ({"name": "n", "code": "abcd"}, "code: 'abcd' is too long"),
        ({"name": "n", "note": "x" * 20_000, "count": 1.5}, "count: expected integer"),
        ({"name": "x" * 20_000, "extra": 1, "ids": [], "flag": "maybe"}, "flag: expected boolean"),
    ],
)
async def test_a_call_not_matching_the_schema_gets_a_short_error_naming_the_argument(sent, message):
    server, calls = _served(_SCHEMA)

    result = await _call(server, sent)

    assert result.is_error
    text = served_text(result)
    assert text.endswith(message)
    assert len(text) < 200
    assert calls == []
