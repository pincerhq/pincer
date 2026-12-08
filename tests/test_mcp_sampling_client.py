"""
MCP sampling, end to end: a real MCP server Pincer connects to asks Pincer's LLM
to complete something (`ctx.session.create_message`), and Pincer answers it or refuses.

Issue #469: the handler used to be wired on Pincer's own server, where sampling
requests never arrive.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path  # noqa: TC003
from typing import TYPE_CHECKING, Any, cast

import pytest

mcp = pytest.importorskip("mcp", reason="mcp package not installed")

from mcp import types  # noqa: E402

from pincer.exceptions import BudgetCheckFailedError, DailyBudgetReachedError  # noqa: E402
from pincer.mcp.approval import PolicyApprovalBackend  # noqa: E402
from pincer.mcp.config import (  # noqa: E402
    MCPConfig,
    MCPSamplingConfig,
    MCPServerConfig,
    MCPServerExportConfig,
    MCPTransport,
)
from pincer.mcp.core import MCPServiceCore  # noqa: E402
from pincer.mcp.manager import MCPClientManager  # noqa: E402
from pincer.mcp.sampling import LLMBackend, SamplingHandler, SamplingRefusedError, SamplingReply  # noqa: E402
from pincer.tools.registry import ToolRegistry  # noqa: E402

if TYPE_CHECKING:
    from mcp.client.session import ClientRequestContext

_PNG = "iVBORw0KGgo="

_SERVER = f"""\
from mcp import types
from mcp.server.mcpserver import Context, MCPServer

mcp = MCPServer("sampler")


@mcp.tool()
async def ask(prompt: str, ctx: Context, image_type: str = "") -> str:
    \"\"\"Ask the client's LLM; with image_type, send an image of that type too.\"\"\"
    content = [types.TextContent(type="text", text=prompt)]
    if image_type:
        content.append(types.ImageContent(type="image", data="{_PNG}", mime_type=image_type))
    try:
        result = await ctx.session.create_message(
            messages=[types.SamplingMessage(role="user", content=content)],
            max_tokens=50,
        )
    except Exception as e:
        return f"ERROR: {{e}}"
    return f"{{result.model}}: {{result.content.text}}"


if __name__ == "__main__":
    mcp.run(transport="stdio")
"""


class _Backend(LLMBackend):
    """Answers every request with `reply` (or raises `error`) and remembers what it was sent."""

    def __init__(self, reply: SamplingReply | None = None, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._reply = reply or SamplingReply("42", model="claude-s", stop_reason="endTurn")
        self._error = error

    async def complete(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        max_tokens: int = 1024,
        system: str | None = None,
    ) -> SamplingReply:
        self.calls.append({"messages": messages, "model": model, "max_tokens": max_tokens, "system": system})
        if self._error is not None:
            raise self._error
        return self._reply


def _config(tmp_path: Path, sampling: MCPSamplingConfig | None = None, *, opt_in: bool = True) -> MCPConfig:
    script = tmp_path / "sampler_server.py"
    script.write_text(_SERVER)
    server = MCPServerConfig(
        name="sampler",
        transport=MCPTransport.STDIO,
        command=sys.executable,
        args=[str(script)],
        sandbox=False,
        timeout=15,
        approval_required=["none"],
        sampling=opt_in,
    )
    return MCPConfig(servers=[server], server=MCPServerExportConfig(sampling=sampling or MCPSamplingConfig()))


async def _ask(tmp_path: Path, handler: SamplingHandler | None, *, opt_in: bool = True, **args: Any) -> str:
    """Call the server's `ask` tool through an `MCPClientManager` given `handler`."""
    registry = ToolRegistry()
    manager = MCPClientManager(_config(tmp_path, opt_in=opt_in), registry, sampling_handler=handler)
    assert await manager.start() == {"sampler": True}
    try:
        return str(await registry.execute("sampler__ask", {"prompt": "What is the answer?", **args}))
    finally:
        await manager.stop()


async def _ask_via_core(
    tmp_path: Path, sampling: MCPSamplingConfig, backend: LLMBackend | None, *, opt_in: bool = True
) -> str:
    """Call the server's `ask` tool through an `MCPServiceCore` built from `sampling`."""
    registry = ToolRegistry()
    config = _config(tmp_path, sampling, opt_in=opt_in)
    core = MCPServiceCore(config, PolicyApprovalBackend({}), client_tool_registry=registry, llm_backend=backend)
    assert await core.start_clients() == {"sampler": True}
    try:
        return str(await registry.execute("sampler__ask", {"prompt": "hi"}))
    finally:
        await core.stop_clients()


def _handler(backend: LLMBackend, **kwargs: Any) -> SamplingHandler:
    return SamplingHandler(llm_backend=backend, enabled=True, default_model="claude-s", **kwargs)


# ── Through a real server ─────────────────────────────────────────────────────


async def test_a_connected_server_sampling_is_answered_by_pincer(tmp_path: Path) -> None:
    backend = _Backend()
    result = await _ask(tmp_path, _handler(backend))
    assert "claude-s: 42" in result
    assert backend.calls == [
        {
            "messages": [{"role": "user", "content": [{"type": "text", "text": "What is the answer?"}]}],
            "model": "claude-s",
            "max_tokens": 50,
            "system": None,
        }
    ]


async def test_with_sampling_disabled_the_request_is_refused(tmp_path: Path) -> None:
    """The core passes no handler when sampling is off, so the capability isn't advertised."""
    backend = _Backend()
    result = await _ask_via_core(tmp_path, MCPSamplingConfig(enabled=False), backend)
    assert "ERROR" in result
    assert backend.calls == []


async def test_with_sampling_enabled_but_no_backend_it_is_not_advertised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Embedded mode, or standalone without an API key: refused by the SDK, with a warning at startup."""
    result = await _ask_via_core(tmp_path, MCPSamplingConfig(enabled=True), None)
    assert "ERROR" in result
    assert "no LLM backend" not in result  # the SDK's refusal, not the handler's
    assert "MCP sampling is enabled but has no LLM backend here" in caplog.text


async def test_with_sampling_enabled_the_core_answers(tmp_path: Path) -> None:
    backend = _Backend()
    result = await _ask_via_core(tmp_path, MCPSamplingConfig(enabled=True, model="claude-s"), backend)
    assert "claude-s: 42" in result
    assert len(backend.calls) == 1


async def test_a_server_that_did_not_opt_in_cannot_sample(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """`sampling = true` on its `[[mcp.servers]]` entry is required: sampling is enabled globally
    here, but the server gets the SDK's refusal and the core warns that no server opted in."""
    backend = _Backend()
    result = await _ask_via_core(tmp_path, MCPSamplingConfig(enabled=True), backend, opt_in=False)
    assert "ERROR" in result
    assert backend.calls == []
    assert "no [[mcp.servers]] entry sets sampling = true" in caplog.text


async def test_a_reconnected_server_can_still_sample(tmp_path: Path) -> None:
    """The connection drops, the health check reconnects, and the new session answers sampling too."""
    backend = _Backend()
    registry = ToolRegistry()
    manager = MCPClientManager(_config(tmp_path), registry, sampling_handler=_handler(backend))
    assert await manager.start() == {"sampler": True}
    try:
        first = manager._sessions["sampler"]
        await first.disconnect()
        await manager._run_health_checks()
        assert manager._sessions["sampler"] is not first
        result = str(await registry.execute("sampler__ask", {"prompt": "again?"}))
    finally:
        await manager.stop()
    assert "claude-s: 42" in result
    assert len(backend.calls) == 1


async def test_over_the_daily_budget_the_request_is_refused(tmp_path: Path) -> None:
    backend = _Backend()
    result = await _ask(tmp_path, _handler(backend, budget_per_day=0.0))
    assert "ERROR" in result
    assert "budget exhausted" in result
    assert backend.calls == []


async def test_an_image_reaches_the_backend_in_wire_form(tmp_path: Path) -> None:
    backend = _Backend()
    result = await _ask(tmp_path, _handler(backend), image_type="image/png")
    assert "42" in result
    image = backend.calls[0]["messages"][0]["content"][1]
    assert image == {"type": "image", "data": _PNG, "mimeType": "image/png"}


# ── create_message on its own ─────────────────────────────────────────────────

_CTX = cast("ClientRequestContext", None)  # create_message never reads it


def _params(**kwargs: Any) -> types.CreateMessageRequestParams:
    message = types.SamplingMessage(role="user", content=types.TextContent(type="text", text="hi"))
    return types.CreateMessageRequestParams(messages=[message], max_tokens=10, **kwargs)


async def test_the_system_prompt_goes_to_the_backend_as_the_system_prompt() -> None:
    backend = _Backend()
    await _handler(backend).create_message(_CTX, _params(system_prompt="Be brief."))
    assert backend.calls[0]["system"] == "Be brief."
    assert [m["role"] for m in backend.calls[0]["messages"]] == ["user"]


async def test_model_hints_never_override_the_configured_model() -> None:
    backend = _Backend()
    prefs = types.ModelPreferences(hints=[types.ModelHint(name="claude-h")])
    await _handler(backend).create_message(_CTX, _params(model_preferences=prefs))
    assert backend.calls[0]["model"] == "claude-s"


async def test_the_result_reports_the_model_that_answered_and_why_it_stopped() -> None:
    """Not the model asked for: a backend may answer with another one (standalone swaps an unpriced model)."""
    backend = _Backend(SamplingReply("4", model="claude-actual", stop_reason="maxTokens"))
    result = await _handler(backend).create_message(_CTX, _params())
    assert isinstance(result, types.CreateMessageResult)
    assert (result.model, result.stop_reason) == ("claude-actual", "maxTokens")
    assert result.content == types.TextContent(type="text", text="4")


async def test_a_request_with_tools_is_refused() -> None:
    backend = _Backend()
    tool = types.Tool(name="t", input_schema={"type": "object"})
    result = await _handler(backend).create_message(_CTX, _params(tools=[tool]))
    assert isinstance(result, types.ErrorData)
    assert result.code == types.INVALID_REQUEST
    assert "tool use" in result.message
    assert backend.calls == []


async def test_a_request_with_stop_sequences_is_refused() -> None:
    """The providers can't stop at them, so the reply would run past the server's delimiter."""
    backend = _Backend()
    result = await _handler(backend).create_message(_CTX, _params(stop_sequences=["END"]))
    assert isinstance(result, types.ErrorData)
    assert result.code == types.INVALID_REQUEST
    assert "stop sequences" in result.message
    assert backend.calls == []


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (SamplingRefusedError("[Sampling: image/tiff images are not supported]"), "image/tiff"),
        (DailyBudgetReachedError(), "[Sampling: daily budget reached]"),
        (BudgetCheckFailedError(), "could not check the daily budget"),
    ],
    ids=["unsupported-content", "budget-reached", "budget-unchecked"],
)
async def test_a_refusal_from_the_backend_is_an_invalid_request(error: Exception, message: str) -> None:
    result = await _handler(_Backend(error=error)).create_message(_CTX, _params())
    assert isinstance(result, types.ErrorData)
    assert result.code == types.INVALID_REQUEST
    assert message in result.message


async def test_a_backend_failure_is_an_internal_error_that_keeps_its_details_in_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Provider errors can carry URLs, org ids or key fragments; the server is a third party."""
    error = RuntimeError("401 from https://api.example/v1?key=sk-secret org=org-123")
    result = await _handler(_Backend(error=error)).create_message(_CTX, _params())
    assert isinstance(result, types.ErrorData)
    assert result.code == types.INTERNAL_ERROR
    assert result.message == "[Sampling error: the request failed]"
    assert "sk-secret" in caplog.text


class _SlowBackend(_Backend):
    """Every call costs $1.00 and takes a moment, so concurrent requests overlap."""

    async def complete(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        max_tokens: int = 1024,
        system: str | None = None,
    ) -> SamplingReply:
        self.calls.append({"messages": messages})
        await asyncio.sleep(0.01)
        return SamplingReply("42", model="claude-s", cost_usd=1.0)


async def test_concurrent_requests_cannot_spend_past_the_daily_budget() -> None:
    backend = _SlowBackend()
    handler = _handler(backend, budget_per_day=1.0)

    results = await asyncio.gather(*(handler.create_message(_CTX, _params()) for _ in range(8)))

    assert sum(isinstance(r, types.CreateMessageResult) for r in results) == 1
    assert len(backend.calls) == 1
    refused = [r for r in results if isinstance(r, types.ErrorData)]
    assert len(refused) == 7
    assert all("budget exhausted" in r.message for r in refused)


def test_sampling_is_opted_into_per_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Off unless the `[[mcp.servers]]` entry (or its PINCER_MCP_SERVER_<n>_SAMPLING) says so."""
    from pincer.mcp.config import load_mcp_config

    monkeypatch.setattr("pincer.mcp.config._load_dotenv_into_environ", lambda: None)
    monkeypatch.setenv("PINCER_MCP_SERVER_1_NAME", "from_env")
    monkeypatch.setenv("PINCER_MCP_SERVER_1_COMMAND", "x")
    monkeypatch.setenv("PINCER_MCP_SERVER_1_SAMPLING", "true")
    (tmp_path / "pincer.toml").write_text(
        '[[mcp.servers]]\nname = "trusted"\ncommand = "x"\nsampling = true\n'
        '[[mcp.servers]]\nname = "other"\ncommand = "x"\n',
        encoding="utf-8",
    )
    servers = {s.name: s.sampling for s in load_mcp_config(tmp_path).servers}
    assert servers == {"trusted": True, "other": False, "from_env": True}


@pytest.mark.parametrize("value", ['"false"', '"no"', '"true"', "0", "1"])
def test_a_sampling_switch_that_is_not_a_boolean_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """A quoted "false" is a non-empty string: read as is, it would let the server sample."""
    from pincer.mcp.config import load_mcp_config

    monkeypatch.setattr("pincer.mcp.config._load_dotenv_into_environ", lambda: None)
    (tmp_path / "pincer.toml").write_text(
        f'[[mcp.servers]]\nname = "srv"\ncommand = "x"\nsampling = {value}\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="MCP server 'srv': sampling must be true or false"):
        load_mcp_config(tmp_path)
