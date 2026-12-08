"""Tests for PincerToolExporter — tool registration, approval logic, ask_user."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("mcp", reason="mcp package not installed")

from mcp import Client  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp_fakes import register_recording_tool, served_text  # noqa: E402

from pincer.core.approval import ApprovalOutcome  # noqa: E402
from pincer.mcp.exporter import PincerToolExporter  # noqa: E402
from pincer.tools.registry import ToolRegistry  # noqa: E402

# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_registry(tool_names: list[str] | None = None):
    reg = ToolRegistry()
    for name in tool_names or []:

        def _make_handler(n: str):
            async def _handler(**_kwargs):
                return f"result:{n}"

            _handler.__name__ = n
            return _handler

        reg.register(name=name, description=f"Tool {name}", handler=_make_handler(name))
    return reg


def _make_fmcp():
    """Return a real MCPServer whose ``_registered`` lists every (name, fn) passed to add_tool."""
    server = MCPServer("test")
    server._registered = []
    add_tool = server.add_tool

    def _add_tool(fn, name=None, **kwargs):
        server._registered.append((name or fn.__name__, fn))
        add_tool(fn, name=name, **kwargs)

    server.add_tool = _add_tool
    return server


# ── export_to ─────────────────────────────────────────────────────────────────


def test_export_creates_mcp_tools():
    reg = _make_registry(["web_search", "email_check"])
    fmcp = _make_fmcp()
    exporter = PincerToolExporter(reg, expose_tools=["web_search", "email_check"])
    count = exporter.export_to(fmcp)
    assert count == 2
    registered_names = [name for name, _ in fmcp._registered]
    assert "pincer_web_search" in registered_names
    assert "pincer_email_check" in registered_names


def test_export_count_matches_whitelist():
    reg = _make_registry(["web_search", "email_check", "calendar_today"])
    fmcp = _make_fmcp()
    exporter = PincerToolExporter(reg, expose_tools=["web_search"])
    count = exporter.export_to(fmcp)
    assert count == 1


def test_export_skips_nonexistent_tool():
    reg = _make_registry(["web_search"])
    fmcp = _make_fmcp()
    exporter = PincerToolExporter(reg, expose_tools=["web_search", "nonexistent_tool"])
    count = exporter.export_to(fmcp)
    # Only web_search registered; nonexistent skipped
    assert count == 1


def test_ask_user_tool_always_registered():
    reg = _make_registry([])
    fmcp = _make_fmcp()
    exporter = PincerToolExporter(reg, expose_tools=[])
    exporter.export_to(fmcp)
    registered_names = [name for name, _ in fmcp._registered]
    assert "pincer_ask_user" in registered_names


def test_registered_names_includes_ask_user():
    reg = _make_registry(["web_search"])
    fmcp = _make_fmcp()
    exporter = PincerToolExporter(reg, expose_tools=["web_search"])
    exporter.export_to(fmcp)
    assert "pincer_ask_user" in exporter.registered_names
    assert "pincer_web_search" in exporter.registered_names


def test_tool_gets_pincer_prefix():
    reg = _make_registry(["web_search"])
    fmcp = _make_fmcp()
    exporter = PincerToolExporter(reg, expose_tools=["web_search"])
    exporter.export_to(fmcp)
    names = [name for name, _ in fmcp._registered]
    assert "pincer_web_search" in names
    assert "web_search" not in names


def test_already_prefixed_tool_not_double_prefixed():
    """If tool is already named 'pincer_foo', it's not exported as 'pincer_pincer_foo'."""
    reg = _make_registry(["pincer_web_search"])
    fmcp = _make_fmcp()
    exporter = PincerToolExporter(reg, expose_tools=["pincer_web_search"])
    exporter.export_to(fmcp)
    names = [name for name, _ in fmcp._registered]
    assert "pincer_web_search" in names
    assert "pincer_pincer_web_search" not in names


# ── Wrapped handler execution ─────────────────────────────────────────────────


async def test_exported_tool_calls_pincer_handler():
    """The registered handler delegates to the Pincer tool registry."""
    reg = _make_registry(["web_search"])
    fmcp = _make_fmcp()

    exporter = PincerToolExporter(reg, expose_tools=["web_search"])
    exporter.export_to(fmcp)

    # Find the handler for pincer_web_search
    handler = next(fn for name, fn in fmcp._registered if name == "pincer_web_search")
    result = await handler(query="MCP security")
    assert "result:web_search" in result


async def test_exported_tool_with_approval_prompts():
    """Approval-required tools call the approval callback before executing."""
    reg = _make_registry(["email_send"])
    fmcp = _make_fmcp()
    approval_cb = AsyncMock(return_value=True)

    exporter = PincerToolExporter(
        reg,
        expose_tools=["email_send"],
        approval_callback=approval_cb,
    )
    exporter.export_to(fmcp)
    handler = next(fn for name, fn in fmcp._registered if name == "pincer_email_send")
    await handler(to="a@b.com", subject="Hi", body="Hello")

    approval_cb.assert_called_once()
    call_args = approval_cb.call_args
    assert call_args[0][0] == "email_send"  # tool name


async def test_exported_tool_approval_denied():
    """When approval is denied the handler returns a [Denied] message."""
    reg = _make_registry(["email_send"])
    fmcp = _make_fmcp()
    approval_cb = AsyncMock(return_value=False)

    exporter = PincerToolExporter(
        reg,
        expose_tools=["email_send"],
        approval_callback=approval_cb,
    )
    exporter.export_to(fmcp)
    handler = next(fn for name, fn in fmcp._registered if name == "pincer_email_send")
    result = await handler(to="a@b.com", subject="Hi", body="Hello")

    assert "[Denied]" in result


@pytest.mark.parametrize(
    ("approval_cb", "expected"),
    [
        (AsyncMock(return_value=ApprovalOutcome.TIMED_OUT), "expired without an answer"),
        (AsyncMock(return_value=ApprovalOutcome.UNAVAILABLE), "(internal error)"),
        (AsyncMock(return_value=ApprovalOutcome.NO_APPROVER), "web chat can't show it"),
        (AsyncMock(side_effect=RuntimeError("boom")), "(internal error)"),
    ],
    ids=["timed_out", "unavailable", "no_approver", "raises"],
)
async def test_exported_tool_not_approved_is_not_reported_as_declined(approval_cb, expected):
    reg = _make_registry(["email_send"])
    fmcp = _make_fmcp()
    exporter = PincerToolExporter(reg, expose_tools=["email_send"], approval_callback=approval_cb)
    exporter.export_to(fmcp)
    handler = next(fn for name, fn in fmcp._registered if name == "pincer_email_send")

    result = await handler(to="a@b.com", subject="Hi", body="Hello")

    assert result.startswith("[Not approved]")
    assert "declined" not in result
    assert expected in result


async def test_approval_not_called_for_non_approval_tools():
    """Read-only tools skip the approval callback entirely."""
    reg = _make_registry(["web_search"])
    fmcp = _make_fmcp()
    approval_cb = AsyncMock(return_value=True)

    exporter = PincerToolExporter(
        reg,
        expose_tools=["web_search"],
        approval_callback=approval_cb,
    )
    exporter.export_to(fmcp)
    handler = next(fn for name, fn in fmcp._registered if name == "pincer_web_search")
    await handler(query="hello")

    approval_cb.assert_not_called()


# ── pincer_ask_user ────────────────────────────────────────────────────────────


async def test_ask_user_proxies_to_callback():
    reg = _make_registry([])
    fmcp = _make_fmcp()
    ask_cb = AsyncMock(return_value="User says yes")

    exporter = PincerToolExporter(reg, expose_tools=[], ask_user_callback=ask_cb)
    exporter.export_to(fmcp)

    handler = next(fn for name, fn in fmcp._registered if name == "pincer_ask_user")
    result = await handler(question="Should I proceed?")

    assert "User says yes" in result
    ask_cb.assert_called_once_with("Should I proceed?")


async def test_ask_user_no_active_channel():
    """When no callback is configured, ask_user returns the unreachable message."""
    reg = _make_registry([])
    fmcp = _make_fmcp()
    exporter = PincerToolExporter(reg, expose_tools=[], ask_user_callback=None)
    exporter.export_to(fmcp)

    handler = next(fn for name, fn in fmcp._registered if name == "pincer_ask_user")
    result = await handler(question="Hello?")
    assert "unreachable" in result


async def test_ask_user_callback_exception_returns_error():
    reg = _make_registry([])
    fmcp = _make_fmcp()
    ask_cb = AsyncMock(side_effect=RuntimeError("channel down"))

    exporter = PincerToolExporter(reg, expose_tools=[], ask_user_callback=ask_cb)
    exporter.export_to(fmcp)

    handler = next(fn for name, fn in fmcp._registered if name == "pincer_ask_user")
    result = await handler(question="Hello?")
    assert "[Error" in result


# ── What MCP clients are served (#466) ────────────────────────────────────────


def _served_echo(*, require_approval: bool = False, approval_callback=None):
    """A real MCPServer exporting the recording tool ``echo``; returns (server, calls)."""
    reg = ToolRegistry()
    calls = register_recording_tool(reg, "echo", require_approval=require_approval)
    server = MCPServer("test")
    PincerToolExporter(reg, expose_tools=["echo"], approval_callback=approval_callback).export_to(server)
    return server, calls


async def test_client_sees_registry_schema_and_calls_with_real_arguments():
    from mcp_fakes import ECHO_SCHEMA

    server, calls = _served_echo()
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert tools["pincer_echo"].input_schema == ECHO_SCHEMA
        assert tools["pincer_echo"].description == "Recording tool echo"

        result = await client.call_tool("pincer_echo", {"message": "hi"})

    assert not result.is_error
    assert json.loads(served_text(result)) == {"message": "hi"}
    assert calls == [{"message": "hi"}]  # an omitted optional argument is not invented


async def test_array_argument_sent_as_json_text_is_decoded():
    server, calls = _served_echo()
    async with Client(server) as client:
        result = await client.call_tool("pincer_echo", {"message": "hi", "tags": '["a", "b"]'})

    assert not result.is_error
    assert calls == [{"message": "hi", "tags": ["a", "b"]}]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, "'message' is a required property"),
        ({"message": 5}, "message: expected string"),
        ({"message": "hi", "tags": "not json"}, "tags: expected array"),
    ],
)
async def test_arguments_not_matching_the_schema_are_rejected(arguments, expected):
    server, calls = _served_echo()
    async with Client(server) as client:
        result = await client.call_tool("pincer_echo", arguments)

    assert result.is_error
    assert expected in served_text(result)
    assert calls == []


async def test_approval_tool_prompts_with_real_arguments():
    approval_cb = AsyncMock(return_value=True)
    server, calls = _served_echo(require_approval=True, approval_callback=approval_cb)
    async with Client(server) as client:
        result = await client.call_tool("pincer_echo", {"message": "hi"})

    assert json.loads(served_text(result)) == {"message": "hi"}
    approval_cb.assert_awaited_once()
    assert approval_cb.call_args[0][0] == "echo"
    assert approval_cb.call_args[0][1]["message"] == "hi"
    assert calls == [{"message": "hi"}]


async def test_two_registry_names_for_one_mcp_name_keep_the_first_tool_whole():
    reg = ToolRegistry()
    first_calls = register_recording_tool(reg, "echo")
    register_recording_tool(reg, "pincer_echo", schema={"type": "object", "properties": {"other": {"type": "string"}}})
    server = MCPServer("test")
    exporter = PincerToolExporter(reg, expose_tools=["echo", "pincer_echo"])

    assert exporter.export_to(server) == 1
    assert exporter.registered_names == ["pincer_echo", "pincer_ask_user"]
    [tool] = [t for t in await server.list_tools() if t.name == "pincer_echo"]
    assert tool.description == "Recording tool echo"
    assert "message" in tool.input_schema["properties"]
    await server.call_tool("pincer_echo", {"message": "hi"})
    assert first_calls == [{"message": "hi"}]


# ── Core-based registries (MCPServiceCore keys tools by MCP name, #323) ──────


async def test_bare_export_name_is_served_from_a_registry_keyed_by_mcp_name(caplog):
    reg = ToolRegistry()
    calls = register_recording_tool(reg, "pincer_echo")
    server = MCPServer("test")
    exporter = PincerToolExporter(reg, expose_tools=["echo"])

    with caplog.at_level("DEBUG", logger="pincer.mcp.exporter"):
        assert exporter.export_to(server) == 1
    assert exporter.registered_names == ["pincer_echo", "pincer_ask_user"]
    assert not [r for r in caplog.records if "not in registry" in r.getMessage()]
    assert json.loads(served_text(await server.call_tool("pincer_echo", {"message": "hi"}))) == {"message": "hi"}
    assert calls == [{"message": "hi"}]


@pytest.mark.parametrize("name", ["custom_tool", "file_write"], ids=["declared", "default_list"])
async def test_registry_keyed_by_mcp_name_keeps_approval(name):
    reg = ToolRegistry()
    calls = register_recording_tool(reg, f"pincer_{name}", require_approval=name == "custom_tool")
    server = MCPServer("test")
    approval_cb = AsyncMock(return_value=False)
    PincerToolExporter(reg, expose_tools=[name], approval_callback=approval_cb).export_to(server)

    result = served_text(await server.call_tool(f"pincer_{name}", {"message": "hi"}))

    assert result.startswith("[Denied]")
    assert approval_cb.call_args[0][1] == {"message": "hi"}
    assert calls == []


async def test_registry_keyed_by_mcp_name_shows_attachment_paths_resolved_on_approval(tmp_path, monkeypatch):
    """The approval prompt is built with the registry's own key (`pincer_send`), so the tool's
    file_path_params are found and the path is shown resolved, with its size."""
    import pincer.tools.attachments as att
    from pincer.storage.workspace import Workspace

    root = tmp_path / "storage" / "workspace"
    workspace = Workspace(root, root)
    workspace.ensure()
    monkeypatch.setattr(att, "_workspace", lambda: workspace)
    (root / "downloads").mkdir(parents=True, exist_ok=True)
    (root / "downloads" / "report.pdf").write_bytes(b"x" * 2500)

    calls: list[dict] = []

    async def send(**kwargs) -> str:
        calls.append(kwargs)
        return "sent"

    reg = ToolRegistry()
    reg.register(
        name="pincer_send",
        description="Send a file.",
        handler=send,
        parameters={"type": "object", "properties": {"path": {"type": "array", "items": {"type": "string"}}}},
        require_approval=True,
        file_path_params=("path",),
    )
    server = MCPServer("test")
    approval_cb = AsyncMock(return_value=False)
    PincerToolExporter(reg, expose_tools=["send"], approval_callback=approval_cb).export_to(server)

    result = served_text(await server.call_tool("pincer_send", {"path": ["report.pdf"]}))

    assert result.startswith("[Denied]")
    assert "• downloads/report.pdf (2 KB)" in approval_cb.call_args[0][1]["path"]
    assert calls == []


def test_calendar_today_alias_in_both_spellings_is_registered_once(caplog):
    server = MCPServer("test")
    exporter = PincerToolExporter(ToolRegistry(), expose_tools=["calendar_today", "pincer_calendar_today"])

    with caplog.at_level("WARNING"):
        assert exporter.export_to(server) == 1
    assert exporter.registered_names == ["pincer_calendar_today", "pincer_ask_user"]
    assert not [r for r in caplog.records if "already exists" in r.getMessage()]


@pytest.mark.parametrize(
    "schema",
    [
        {},  # no type: would make the whole tools/list response invalid
        {"type": "array"},
        {"type": "object", "properties": {"x": {"type": "no-such-type"}}},
        {"type": "object", "properties": {"x": {"$ref": "#/$defs/Nope"}}},
        {"type": "object", "properties": {"x": {"type": "string", "x-mcp-header": "bad name"}}},
    ],
)
async def test_tool_with_invalid_schema_is_skipped_not_fatal(schema, caplog):
    reg = ToolRegistry()
    register_recording_tool(reg, "broken", schema=schema)
    register_recording_tool(reg, "echo")
    server = MCPServer("test")

    assert PincerToolExporter(reg, expose_tools=["broken", "echo"]).export_to(server) == 1
    assert "MCP export: skipping tool 'broken'" in caplog.text
    async with Client(server) as client:  # the other tools stay listed for a real client
        names = {t.name for t in (await client.list_tools()).tools}
    assert names == {"pincer_echo", "pincer_ask_user"}
