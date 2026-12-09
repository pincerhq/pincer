"""Tests for AnthropicCompatibleProvider."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import anthropic_sse as sse
import pytest
from anthropic.types import Message, TextBlock, ToolUseBlock, Usage
from pydantic import SecretStr

from pincer.config.pricing import TokenUsage
from pincer.llm.base import ImageContent, LLMMessage, MessageRole, ToolCall

MODULE = "pincer.llm.anthropic_common"


def _make_message(text: str = "Hi!", model: str = "claude-x") -> Message:
    return Message.model_construct(
        content=[TextBlock.model_construct(type="text", text=text)],
        model=model,
        usage=Usage.model_construct(input_tokens=10, output_tokens=5),
        stop_reason="end_turn",
    )


def _final_stream(message: Message) -> MagicMock:
    """A `messages.stream()` context manager whose final message is `message`."""
    stream = MagicMock()
    stream.get_final_message = AsyncMock(return_value=message)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=stream)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _failing_stream(err: Exception) -> MagicMock:
    """A `messages.stream()` context manager that fails when the request is sent."""
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(side_effect=err)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


@pytest.fixture
def anthropic_settings():
    from pincer.config import Settings

    return Settings(
        anthropic_api_key="sk-ant-test",  # type: ignore[arg-type]
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="anthropic",
        default_model="claude-x",
    )


def test_well_known_anthropic_uses_default_endpoint(anthropic_settings):
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_cls.return_value = MagicMock()
        AnthropicCompatibleProvider(anthropic_settings, "anthropic")

    kwargs = mock_cls.call_args.kwargs
    assert kwargs["api_key"] == "sk-ant-test"
    assert kwargs["base_url"] is None


def test_compatible_uses_custom_base_url_and_key():
    from pincer.config import Settings
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    settings = Settings(
        anthropic_api_key="sk-ant-test",  # type: ignore[arg-type]
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="my-claude",
        default_model="claude-x",
        anthropic_compatible_provider="my-claude",
        anthropic_compatible_base_url="https://proxy.example/v1",
        anthropic_compatible_api_key="proxy-key",  # type: ignore[arg-type]
    )

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_cls.return_value = MagicMock()
        AnthropicCompatibleProvider(settings, "my-claude")

    kwargs = mock_cls.call_args.kwargs
    assert kwargs["base_url"] == "https://proxy.example/v1"
    assert kwargs["api_key"] == "proxy-key"


def test_compatible_empty_key_uses_placeholder():
    from pincer.config import Settings
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    settings = Settings(
        anthropic_api_key="sk-ant-test",  # type: ignore[arg-type]
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="proxy",
        anthropic_compatible_provider="proxy",
        anthropic_compatible_base_url="https://proxy.example/v1",
    )

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_cls.return_value = MagicMock()
        AnthropicCompatibleProvider(settings, "proxy")

    assert mock_cls.call_args.kwargs["api_key"] == "none"


def test_anthropic_model_override():
    from pincer.config import Settings
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    settings = Settings(
        anthropic_api_key="sk-ant-test",  # type: ignore[arg-type]
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="anthropic",
        default_model="claude-sonnet-4-5-20250929",
        anthropic_model="claude-opus-4-6",
        _env_file=None,  # type: ignore[call-arg]
    )
    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_cls.return_value = MagicMock()
        provider = AnthropicCompatibleProvider(settings, "anthropic")
    assert provider._default_model == "claude-opus-4-6"


def test_anthropic_compatible_model_falls_back_to_default():
    from pincer.config import Settings
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    settings = Settings(
        anthropic_api_key="sk-ant-test",  # type: ignore[arg-type]
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="my-claude",
        default_model="claude-sonnet-4-5-20250929",
        anthropic_compatible_provider="my-claude",
        anthropic_compatible_base_url="https://proxy/v1",
        # anthropic_compatible_model unset → falls back to default_model
        _env_file=None,  # type: ignore[call-arg]
    )
    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_cls.return_value = MagicMock()
        provider = AnthropicCompatibleProvider(settings, "my-claude")
    assert provider._default_model == "claude-sonnet-4-5-20250929"


@pytest.mark.asyncio
async def test_complete_returns_content(anthropic_settings):
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_client = MagicMock()
        mock_client.messages.stream = MagicMock(return_value=_final_stream(_make_message("Hello!")))
        mock_client.close = AsyncMock()
        mock_cls.return_value = mock_client

        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        result = await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])

    assert result.content == "Hello!"
    assert result.model == "claude-x"
    assert result.provider == "anthropic"  # stamps the serving provider
    assert result.input_tokens == 10
    assert result.output_tokens == 5


def test_missing_anthropic_key_raises():
    from pincer.config import Settings
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    settings = Settings(
        anthropic_api_key="",  # type: ignore[arg-type]
        openai_api_key="sk-oai",  # type: ignore[arg-type]  (some provider must be set)
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="openai",
        _env_file=None,  # type: ignore[call-arg]
    )
    with patch(f"{MODULE}.AsyncAnthropic"), pytest.raises(ValueError, match="PINCER_ANTHROPIC_API_KEY"):
        AnthropicCompatibleProvider(settings, "anthropic")


@pytest.mark.asyncio
async def test_complete_parses_tool_use(anthropic_settings):
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    tool_block = ToolUseBlock.model_construct(type="tool_use", id="t1", name="search", input={"q": "x"})
    msg = Message.model_construct(
        content=[tool_block],
        model="claude-x",
        usage=Usage.model_construct(input_tokens=3, output_tokens=2),
        stop_reason="tool_use",
    )

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_client = MagicMock()
        mock_client.messages.stream = MagicMock(return_value=_final_stream(msg))
        mock_cls.return_value = mock_client

        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        result = await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])

    assert result.has_tool_calls
    assert result.tool_calls[0].name == "search"
    assert result.tool_calls[0].arguments == {"q": "x"}


@pytest.mark.asyncio
async def test_complete_passes_system_and_tools(anthropic_settings):
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_client = MagicMock()
        mock_client.messages.stream = MagicMock(return_value=_final_stream(_make_message()))
        mock_cls.return_value = mock_client

        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        tools = [{"name": "t", "description": "d", "input_schema": {"type": "object"}}]
        await provider.complete(
            [LLMMessage(role=MessageRole.USER, content="hi")],
            tools=tools,
            system="be nice",
        )

    kwargs = mock_client.messages.stream.call_args.kwargs
    # tools and system pass through with their cache breakpoints, the 5-minute kind by default (issue #357, D9)
    assert kwargs["system"] == [{"type": "text", "text": "be nice", "cache_control": {"type": "ephemeral"}}]
    sent = kwargs["tools"]
    assert [{k: v for k, v in t_.items() if k != "cache_control"} for t_ in sent] == tools
    assert sent[-1]["cache_control"] == {"type": "ephemeral"}


@pytest.mark.asyncio
async def test_complete_wraps_status_error(anthropic_settings):
    import anthropic

    from pincer.exceptions import LLMError
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    err = anthropic.APIStatusError("bad", response=MagicMock(status_code=400), body={})

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_client = MagicMock()
        mock_client.messages.stream = MagicMock(return_value=_failing_stream(err))
        mock_cls.return_value = mock_client

        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        with pytest.raises(LLMError, match="Anthropic API error"):
            await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])


@pytest.mark.asyncio
async def test_convert_handles_images_tool_results(anthropic_settings):
    """Exercise the message-conversion branches (images, tool_use, tool_result)."""
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_client = MagicMock()
        mock_client.messages.stream = MagicMock(return_value=_final_stream(_make_message()))
        mock_cls.return_value = mock_client

        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        messages = [
            LLMMessage(role=MessageRole.SYSTEM, content="ignored"),
            LLMMessage(
                role=MessageRole.USER,
                content="look",
                images=[ImageContent(data="abc", media_type="image/png")],
            ),
            LLMMessage(
                role=MessageRole.ASSISTANT,
                content="calling",
                tool_calls=[ToolCall(id="t1", name="search", arguments={"q": "x"})],
            ),
            LLMMessage(role=MessageRole.TOOL_RESULT, content="result", tool_call_id="t1"),
        ]
        await provider.complete(messages)

    sent = mock_client.messages.stream.call_args.kwargs["messages"]
    assert sent[0]["role"] == "user"  # first message must be user


@pytest.mark.asyncio
async def test_complete_retries_then_succeeds(anthropic_settings):
    import anthropic

    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    rate_err = anthropic.RateLimitError("slow down", response=MagicMock(headers={"retry-after": "0"}), body={})
    create = MagicMock(side_effect=[_failing_stream(rate_err), _final_stream(_make_message("after retry"))])

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls, patch(f"{MODULE}.asyncio.sleep", new_callable=AsyncMock):
        mock_client = MagicMock()
        mock_client.messages.stream = create
        mock_cls.return_value = mock_client

        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        result = await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])

    assert result.content == "after retry"
    assert create.call_count == 2


@pytest.mark.asyncio
async def test_complete_accepts_max_tokens_the_sdk_refuses_to_send_unstreamed(anthropic_settings):
    """PINCER_MAX_TOKENS=32768: the real SDK raises "Streaming is required for
    operations that may take longer than 10 minutes" on a non-streaming call."""
    import json

    import httpx2

    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    events = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-x",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 0},
            },
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello!"}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 5},
        },
        {"type": "message_stop"},
    ]
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    sent: list[dict] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
    await provider._client.close()
    sse.serve_anthropic(provider, handler)

    result = await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")], max_tokens=32768)
    await provider.close()

    assert result.content == "Hello!"
    assert result.stop_reason == "end_turn"
    assert sent[0]["max_tokens"] == 32768
    assert sent[0]["stream"] is True


@pytest.mark.asyncio
async def test_complete_rate_limit_exhausted(anthropic_settings):
    import anthropic

    from pincer.exceptions import LLMRateLimitError
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    rate_err = anthropic.RateLimitError("slow down", response=MagicMock(headers={"retry-after": "0"}), body={})

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls, patch(f"{MODULE}.asyncio.sleep", new_callable=AsyncMock):
        mock_client = MagicMock()
        mock_client.messages.stream = MagicMock(return_value=_failing_stream(rate_err))
        mock_cls.return_value = mock_client

        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        with pytest.raises(LLMRateLimitError):
            await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])


def _streaming(message: Message, *texts: str, then: Exception | None = None) -> MagicMock:
    """A `messages.stream()` context manager that streams `texts`, then raises `then` or finishes on `message`."""

    async def text_stream():
        for text in texts:
            yield text
        if then is not None:
            raise then

    stream = MagicMock(text_stream=text_stream())
    stream.get_final_message = AsyncMock(return_value=message)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=stream)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def _rate_limit(retry_after: str):
    import anthropic

    return anthropic.RateLimitError("slow down", response=MagicMock(headers={"retry-after": retry_after}), body={})


async def _stream_into(
    events: list[Any], mocks: dict[str, MagicMock], anthropic_settings: Any, *streams: MagicMock
) -> None:
    """One `stream_turn` over `streams`: its events are appended to `events` as they come, so a
    test still sees them when it raises; `mocks` gets "create" (`messages.stream`) and "sleep"."""
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    mocks["create"] = MagicMock(side_effect=list(streams))
    with (
        patch(f"{MODULE}.AsyncAnthropic") as mock_cls,
        patch(f"{MODULE}.asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        mocks["sleep"] = sleep
        mock_client = MagicMock()
        mock_client.messages.stream = mocks["create"]
        mock_cls.return_value = mock_client
        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        async for event in provider.stream_turn([LLMMessage(role=MessageRole.USER, content="hi")]):
            events.append(event)


@pytest.mark.asyncio
async def test_stream_turn_retries_a_rate_limit_before_its_first_event(anthropic_settings):
    """Nothing has streamed yet, so asking again is safe: the same policy as complete()."""
    events: list[Any] = []
    mocks: dict[str, MagicMock] = {}
    await _stream_into(
        events,
        mocks,
        anthropic_settings,
        _failing_stream(_rate_limit("2")),
        _streaming(_make_message("after retry"), "after retry"),
    )

    assert [e.text for e in events if e.response is None] == ["after retry"]
    assert events[-1].response.content == "after retry"
    assert mocks["create"].call_count == 2
    assert [c.args for c in mocks["sleep"].await_args_list] == [(2.0,)]


@pytest.mark.asyncio
async def test_stream_turn_never_retries_a_rate_limit_after_its_first_event(anthropic_settings):
    """The caller already has "Hel": asking again would stream it twice."""
    from pincer.exceptions import LLMRateLimitError

    events: list[Any] = []
    mocks: dict[str, MagicMock] = {}
    with pytest.raises(LLMRateLimitError):
        await _stream_into(
            events,
            mocks,
            anthropic_settings,
            _streaming(_make_message("Hello"), "Hel", then=_rate_limit("0")),
            _streaming(_make_message("Hello"), "Hello"),
        )

    assert [e.text for e in events] == ["Hel"]
    assert mocks["create"].call_count == 1
    mocks["sleep"].assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_turn_rate_limit_error(anthropic_settings):
    """Three attempts in all, waiting retry-after·2^attempt between them, as complete() does."""
    from pincer.exceptions import LLMRateLimitError

    mocks: dict[str, MagicMock] = {}
    with pytest.raises(LLMRateLimitError):
        await _stream_into([], mocks, anthropic_settings, *(_failing_stream(_rate_limit("1")) for _ in range(3)))

    assert mocks["create"].call_count == 3
    assert [c.args for c in mocks["sleep"].await_args_list] == [(1.0,), (2.0,)]


@pytest.mark.asyncio
async def test_stream_turn_status_error(anthropic_settings):
    import anthropic

    from pincer.exceptions import LLMError
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    err = anthropic.APIStatusError("server", response=MagicMock(status_code=500), body={})
    stream_cm = MagicMock()
    stream_cm.__aenter__ = AsyncMock(side_effect=err)
    stream_cm.__aexit__ = AsyncMock(return_value=False)

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_client = MagicMock()
        mock_client.messages.stream = MagicMock(return_value=stream_cm)
        mock_cls.return_value = mock_client

        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        with pytest.raises(LLMError, match="stream error"):
            async for _ in provider.stream_turn([LLMMessage(role=MessageRole.USER, content="hi")]):
                pass


@pytest.mark.asyncio
async def test_complete_connection_error(anthropic_settings):
    import anthropic

    from pincer.exceptions import LLMError
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    err = anthropic.APIConnectionError(request=MagicMock())

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_client = MagicMock()
        mock_client.messages.stream = MagicMock(return_value=_failing_stream(err))
        mock_cls.return_value = mock_client

        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        with pytest.raises(LLMError, match="connection error"):
            await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])


@pytest.mark.asyncio
async def test_validate_merges_and_drops_orphans(anthropic_settings):
    """Consecutive same-role messages merge; orphaned tool_use is stripped."""
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_client = MagicMock()
        mock_client.messages.stream = MagicMock(return_value=_final_stream(_make_message()))
        mock_cls.return_value = mock_client

        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        messages = [
            LLMMessage(role=MessageRole.USER, content="one"),
            LLMMessage(role=MessageRole.USER, content="two"),
            # orphaned tool_use (no matching tool_result) → dropped
            LLMMessage(
                role=MessageRole.ASSISTANT,
                content="",
                tool_calls=[ToolCall(id="orphan", name="t", arguments={})],
            ),
        ]
        await provider.complete(messages)

    sent = mock_client.messages.stream.call_args.kwargs["messages"]
    # the two consecutive user messages were merged into one
    assert sent[0]["role"] == "user"
    assert "one" in sent[0]["content"] and "two" in sent[0]["content"]


@pytest.mark.asyncio
async def test_close(anthropic_settings):
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    with patch(f"{MODULE}.AsyncAnthropic") as mock_cls:
        mock_client = MagicMock()
        mock_client.close = AsyncMock()
        mock_cls.return_value = mock_client

        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        await provider.close()

    mock_client.close.assert_awaited_once()


# ── Thinking blocks (issue #345) ─────────────────────

_THOUGHT = "SECRET-THOUGHT-7f3a"
_SIGNATURE = "SIG-7f3a-signature"
_REDACTED = "REDACTED-7f3a-data"
_THINKING_API = [
    {"type": "thinking", "thinking": _THOUGHT, "signature": _SIGNATURE},
    {"type": "redacted_thinking", "data": _REDACTED},
]


def _wire(settings) -> str:
    """The wire of the 'anthropic' provider on these settings: its name and default model."""
    return f"anthropic:{settings.anthropic_model or settings.default_model}"


_THINKING_REPLY = (
    [sse.thinking(_THOUGHT, _SIGNATURE), sse.redacted(_REDACTED), sse.text("Hello!"), sse.tool_use("toolu_1", "t", {})],
    "tool_use",
)


async def _sent_messages(settings, messages: list[LLMMessage]) -> list[dict]:
    """The `messages` of the request the provider really sends for this history."""
    async with sse.ScriptedAnthropic(settings, [([sse.text("ok")], "end_turn")]) as llm:
        await llm.provider.complete(messages)
    return llm.requests[0]["messages"]


async def test_complete_keeps_the_output_verbatim_in_order_and_the_wire_that_produced_it(anthropic_settings):
    async with sse.ScriptedAnthropic(anthropic_settings, [_THINKING_REPLY]) as llm:
        result = await llm.provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])

    assert result.raw == [
        *_THINKING_API,
        {"type": "text", "text": "Hello!"},
        {"type": "tool_use", "id": "toolu_1", "name": "t", "input": {}},
    ]
    assert result.wire == _wire(anthropic_settings)
    assert result.content == "Hello!"
    assert [tc.id for tc in result.tool_calls] == ["toolu_1"]


async def test_stream_turn_keeps_thinking_blocks_and_never_streams_them_as_text(anthropic_settings):
    async with sse.ScriptedAnthropic(anthropic_settings, [_THINKING_REPLY]) as llm:
        events = [e async for e in llm.provider.stream_turn([LLMMessage(role=MessageRole.USER, content="hi")])]

    assert "".join(e.text for e in events) == "Hello!"
    final = events[-1].response
    assert final is not None
    assert final.raw[:2] == _THINKING_API
    assert [b["type"] for b in final.raw] == ["thinking", "redacted_thinking", "text", "tool_use"]
    assert final.wire == _wire(anthropic_settings)
    assert final.content == "Hello!"


async def test_tool_call_turn_sends_its_raw_output_verbatim(anthropic_settings):
    call = ToolCall(id="toolu_1", name="t", arguments={"a": 1})
    raw = [
        *_THINKING_API,
        {"type": "text", "text": "Checking."},
        {"type": "tool_use", "id": "toolu_1", "name": "t", "input": {"a": 1}},
    ]
    sent = await _sent_messages(
        anthropic_settings,
        [
            LLMMessage(role=MessageRole.USER, content="hi"),
            LLMMessage(
                role=MessageRole.ASSISTANT,
                content="Checking.",
                tool_calls=[call],
                raw=raw,
                wire=_wire(anthropic_settings),
            ),
            LLMMessage(role=MessageRole.TOOL_RESULT, content="42", tool_call_id="toolu_1"),
        ],
    )

    assert sent[1] == {
        "role": "assistant",
        "content": [
            *_THINKING_API,
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "toolu_1", "name": "t", "input": {"a": 1}},
        ],
    }


async def test_text_turn_sends_its_thinking_and_text_as_recorded(anthropic_settings):
    wire = _wire(anthropic_settings)
    sent = await _sent_messages(
        anthropic_settings,
        [
            LLMMessage(role=MessageRole.USER, content="hi"),
            LLMMessage(
                role=MessageRole.ASSISTANT,
                content="Hello!",
                raw=[*_THINKING_API, {"type": "text", "text": "Hello!"}],
                wire=wire,
            ),
            LLMMessage(role=MessageRole.USER, content="again"),
        ],
    )

    assert sent[1] == {"role": "assistant", "content": [*_THINKING_API, {"type": "text", "text": "Hello!"}]}


async def test_text_turn_without_text_never_sends_thinking_alone(anthropic_settings):
    sent = await _sent_messages(
        anthropic_settings,
        [
            LLMMessage(role=MessageRole.USER, content="hi"),
            LLMMessage(role=MessageRole.ASSISTANT, content="", raw=list(_THINKING_API), wire=_wire(anthropic_settings)),
            LLMMessage(role=MessageRole.USER, content="again"),
        ],
    )

    assert sent[1] == {"role": "assistant", "content": ""}  # exactly as without thinking


async def test_merging_assistant_turns_keeps_each_messages_blocks_in_order(anthropic_settings):
    call = ToolCall(id="toolu_1", name="t", arguments={})
    sent = await _sent_messages(
        anthropic_settings,
        [
            LLMMessage(role=MessageRole.USER, content="hi"),
            LLMMessage(role=MessageRole.ASSISTANT, content="One moment."),
            LLMMessage(
                role=MessageRole.ASSISTANT,
                content="",
                tool_calls=[call],
                raw=[*_THINKING_API, {"type": "tool_use", "id": "toolu_1", "name": "t", "input": {}}],
                wire=_wire(anthropic_settings),
            ),
            LLMMessage(role=MessageRole.TOOL_RESULT, content="42", tool_call_id="toolu_1"),
        ],
    )

    assert sent[1] == {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "One moment."},
            *_THINKING_API,
            {"type": "tool_use", "id": "toolu_1", "name": "t", "input": {}},
        ],
    }


async def test_orphaned_tool_call_turn_is_dropped_with_its_thinking(anthropic_settings):
    orphan = ToolCall(id="orphan", name="t", arguments={})
    sent = await _sent_messages(
        anthropic_settings,
        [
            LLMMessage(role=MessageRole.USER, content="hi"),
            LLMMessage(
                role=MessageRole.ASSISTANT,
                content="",
                tool_calls=[orphan],
                raw=[*_THINKING_API, {"type": "tool_use", "id": "orphan", "name": "t", "input": {}}],
                wire=_wire(anthropic_settings),
            ),
            LLMMessage(role=MessageRole.USER, content="again"),
        ],
    )

    assert sent == [{"role": "user", "content": "hi\nagain"}]


async def test_an_error_result_is_sent_flagged_and_a_plain_result_is_not(anthropic_settings):
    calls = [ToolCall(id="toolu_a", name="t", arguments={}), ToolCall(id="toolu_b", name="t", arguments={})]
    sent = await _sent_messages(
        anthropic_settings,
        [
            LLMMessage(role=MessageRole.USER, content="hi"),
            LLMMessage(role=MessageRole.ASSISTANT, content="", tool_calls=calls),
            LLMMessage(role=MessageRole.TOOL_RESULT, content="42", tool_call_id="toolu_a"),
            LLMMessage(role=MessageRole.TOOL_RESULT, content="(interrupted)", tool_call_id="toolu_b", is_error=True),
        ],
    )

    assert sent[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_a", "content": "42"},
        {"type": "tool_result", "tool_use_id": "toolu_b", "content": "(interrupted)", "is_error": True},
    ]


def test_an_error_result_reaches_an_openai_wire_provider_as_its_text_only():
    from pincer.llm.openai_common import convert_messages_to_openai

    def history(is_error: bool) -> list[LLMMessage]:
        return [
            LLMMessage(role=MessageRole.USER, content="hi"),
            LLMMessage(
                role=MessageRole.ASSISTANT, content="", tool_calls=[ToolCall(id="call_1", name="t", arguments={})]
            ),
            LLMMessage(role=MessageRole.TOOL_RESULT, content="(interrupted)", tool_call_id="call_1", is_error=is_error),
        ]

    assert history(True)[2].is_error  # precondition
    assert convert_messages_to_openai(history(True)) == convert_messages_to_openai(history(False))


# ── Effort and thinking settings (issue #345) ─────────────────────

_HI = [LLMMessage(role=MessageRole.USER, content="hi")]
_OK_REPLY = ([sse.text("ok")], "end_turn")


async def _sent_request(settings, method: str = "complete", **call_kwargs) -> dict:
    """The request body the provider really sends for one call of `method`."""
    async with sse.ScriptedAnthropic(settings, [_OK_REPLY]) as llm:
        if method == "complete":
            await llm.provider.complete(_HI, **call_kwargs)
        else:
            _ = [e async for e in getattr(llm.provider, method)(_HI, **call_kwargs)]
    assert len(llm.requests) == 1
    return llm.requests[0]


def _compatible(settings, model: str):
    return settings.model_copy(
        update={
            "default_provider": "my-claude",
            "anthropic_compatible_provider": "my-claude",
            "anthropic_compatible_base_url": "https://proxy.example/v1",
            "anthropic_compatible_model": model,
            "temperature": 0.7,
        }
    )


async def _compatible_request(settings, model: str, method: str, **call_kwargs) -> dict:
    """The request body sent to a compatible endpoint that serves `model` (the setting `temperature` is 0.7)."""
    async with sse.ScriptedAnthropic(_compatible(settings, model), [_OK_REPLY], provider="my-claude") as llm:
        if method == "complete":
            await llm.provider.complete(_HI, **call_kwargs)
        else:
            _ = [e async for e in llm.provider.stream_turn(_HI, **call_kwargs)]
    assert len(llm.requests) == 1
    return llm.requests[0]


# ── No temperature on the Anthropic wire (the 2026-10-21 API rejects it on every model) ──

# Models that used to be sent a temperature, models that never were, and names Pincer does not recognise
_USED_TO_TAKE_TEMPERATURE = (
    "claude-haiku-4-5-20251001",
    "claude-sonnet-4-5",
    "claude-opus-4-5",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-3-5-sonnet-20241022",
    "claude-x",
    "local-model",
    "voice-fast",
)
_NEVER_TOOK_TEMPERATURE = ("claude-sonnet-5-5", "claude-opus-4-7", "claude-haiku-5-5")


class TestNoTemperatureOnTheAnthropicWire:
    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    @pytest.mark.parametrize("passed", [0.3, 0, None])
    async def test_the_summary_model_is_sent_no_temperature_whatever_the_caller_passes(
        self, anthropic_settings, method, passed
    ):
        settings = anthropic_settings.model_copy(update={"default_model": "claude-haiku-4-5-20251001"})
        body = await _sent_request(settings, method, temperature=passed, max_tokens=150)

        assert (body["model"], body["max_tokens"]) == ("claude-haiku-4-5-20251001", 150)  # the request is real
        assert "temperature" not in body

    @pytest.mark.parametrize("thinking", ["", "adaptive"])
    @pytest.mark.parametrize("model", [*_USED_TO_TAKE_TEMPERATURE, *_NEVER_TOOK_TEMPERATURE])
    async def test_no_model_is_sent_the_configured_temperature(self, anthropic_settings, model, thinking):
        settings = anthropic_settings.model_copy(
            update={"default_model": model, "temperature": 0.7, "thinking": thinking}
        )
        body = await _sent_request(settings)

        assert body["model"] == model
        if thinking == "adaptive" and model in _ADAPTIVE_MODELS:
            assert body["thinking"]["type"] == "adaptive"  # precondition: thinking is on, as it was when the rule bit
        assert "temperature" not in body

    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    async def test_a_compatible_endpoint_is_sent_no_temperature(self, anthropic_settings, method):
        settings = anthropic_settings.model_copy(
            update={
                "default_provider": "my-claude",
                "anthropic_compatible_provider": "my-claude",
                "anthropic_compatible_base_url": "https://proxy.example/v1",
                "anthropic_compatible_model": "claude-haiku-4-5-20251001",
                "temperature": 0.7,
            }
        )
        async with sse.ScriptedAnthropic(settings, [_OK_REPLY], provider="my-claude") as llm:
            if method == "complete":
                await llm.provider.complete(_HI, temperature=0.3)
            else:
                _ = [e async for e in llm.provider.stream_turn(_HI, temperature=0.3)]

        assert [r["model"] for r in llm.requests] == ["claude-haiku-4-5-20251001"]
        assert "temperature" not in llm.requests[0]

    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    @pytest.mark.parametrize(
        ("passed", "sent"), [(0.3, 0.3), (0, 0), (None, 0.7)], ids=["the caller's", "a zero", "the setting"]
    )
    @pytest.mark.parametrize("model", ["deepseek-chat", "kimi-k2"])
    async def test_a_compatible_endpoint_serving_a_name_outside_claudes_scheme_keeps_its_temperature(
        self, anthropic_settings, method, passed, sent, model
    ):
        """The SDK has no `temperature` keyword any more; the value goes in the request body as an extra, as the
        removed rule did for such names (DeepSeek, Kimi, a LiteLLM route)."""
        body = await _compatible_request(anthropic_settings, model, method, temperature=passed)

        assert body["model"] == model  # the request is real
        assert body["temperature"] == sent

    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    @pytest.mark.parametrize(
        "model",
        ["claude-sonnet-5-5", "claude-3-5-sonnet-20241022", "anthropic/claude-3-opus", "claude-x", "Claude-Next"],
    )
    async def test_a_compatible_endpoint_serving_any_claude_name_is_sent_none(self, anthropic_settings, method, model):
        body = await _compatible_request(anthropic_settings, model, method, temperature=0.3)

        assert body["model"] == model
        assert "temperature" not in body

    @pytest.mark.parametrize("model", ["deepseek-chat", "local-model"])
    async def test_the_built_in_provider_is_sent_none_whatever_the_name(self, anthropic_settings, model):
        settings = anthropic_settings.model_copy(update={"default_model": model, "temperature": 0.7})
        body = await _sent_request(settings, temperature=0.3)

        assert body["model"] == model
        assert "temperature" not in body

    async def test_a_compaction_request_keeps_both_extras(self, anthropic_settings):
        settings = _compatible(anthropic_settings, "deepseek-chat")
        async with sse.ScriptedAnthropic(settings, [_OK_REPLY], provider="my-claude") as llm:
            await llm.provider.compact(_HI)

        body = llm.requests[0]
        assert body["temperature"] == 0.7 and body["compaction"] == {"type": "summarize"}  # both extras went out


# Models of the table above that take adaptive thinking (what the precondition in the test above expects)
_ADAPTIVE_MODELS = frozenset(
    {"claude-opus-4-6", "claude-sonnet-4-6", "claude-sonnet-5-5", "claude-opus-4-7", "claude-haiku-5-5"}
)


# What a request thinking on the 5.x generation carries on an endpoint with the binding controls (issue #358)
_DROP_BLOCK_THINKING = {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
_THINKS_BY_DEFAULT = (
    "claude-sonnet-5",
    "claude-opus-5",
    "claude-opus-5-1",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
    "claude-haiku-6",
    "claude-opus-5-5",
    "claude-fable-5-1",
    "claude-mythos-5-1",
)


class TestReasoningSettings:
    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    async def test_global_effort_and_thinking_reach_the_request(self, anthropic_settings, method):
        settings = anthropic_settings.model_copy(
            update={"default_model": "claude-haiku-5-5", "reasoning_effort": "low", "thinking": "adaptive"}
        )
        body = await _sent_request(settings, method)

        assert body["model"] == "claude-haiku-5-5"
        assert body["output_config"] == {"effort": "low"}
        assert body["thinking"] == _DROP_BLOCK_THINKING  # the 'anthropic' endpoint takes the binding controls

    @pytest.mark.parametrize(
        "model",
        [
            "claude-haiku-4-5-20251001",
            "claude-sonnet-4-5",
            "claude-opus-4-5",
            "claude-opus-4-6",
            "claude-sonnet-4-6",
            "claude-opus-4-7",
            "claude-sonnet-5",
            "claude-opus-5",
            "claude-opus-5-1",
            "claude-sonnet-5-5",
            "claude-haiku-5-5",
            "claude-haiku-6",
            "claude-opus-5-5",
            "claude-fable-5-1",
            "claude-mythos-5-1",
            "claude-3-5-sonnet-20241022",
        ],
    )
    async def test_empty_settings_send_what_they_sent_before_except_the_binding_on_a_model_that_thinks(
        self, anthropic_settings, model
    ):
        """Issue #358: a model that thinks by default also gets adaptive thinking with `block_binding`, as
        it thinks adaptively either way; every other model is sent what it always was, minus the temperature
        that no Anthropic-wire request carries any more."""
        settings = anthropic_settings.model_copy(update={"default_model": model})
        assert (settings.reasoning_effort, settings.thinking) == ("", "")
        body = await _sent_request(settings)

        binds = model in _THINKS_BY_DEFAULT
        assert set(body) == {"model", "max_tokens", "messages", "stream"} | ({"thinking"} if binds else set())
        if binds:
            assert body["thinking"] == _DROP_BLOCK_THINKING

    @staticmethod
    async def _two_requests(settings) -> None:
        async with sse.ScriptedAnthropic(settings, [_OK_REPLY, _OK_REPLY]) as llm:
            await llm.provider.complete(_HI)
            await llm.provider.complete(_HI)
        assert len(llm.requests) == 2

    @pytest.mark.parametrize(
        ("model", "update", "setting"),
        [
            # unrecognised: a deployment name that hides the Claude model
            ("voice-fast-warn-once", {"reasoning_effort": "low"}, "reasoning_effort=low"),
            # recognised, but the model rejects the setting
            ("us.anthropic.claude-haiku-4-5-warn-once", {"thinking": "adaptive"}, "thinking=adaptive"),
        ],
    )
    async def test_a_dropped_setting_warns_once(self, anthropic_settings, caplog, model, update, setting):
        settings = anthropic_settings.model_copy(update={"default_model": model, **update})
        with caplog.at_level(logging.DEBUG, logger="pincer"):
            await self._two_requests(settings)

        lines = [r for r in caplog.records if model in r.getMessage() and setting in r.getMessage()]
        assert [r.levelno for r in lines] == [logging.WARNING, logging.DEBUG]

    async def test_empty_settings_never_warn_for_an_unrecognised_model(self, anthropic_settings, caplog):
        settings = anthropic_settings.model_copy(update={"default_model": "voice-fast-benign"})
        with caplog.at_level(logging.DEBUG, logger="pincer"):
            await self._two_requests(settings)

        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    async def test_call_arguments_replace_the_global_settings(self, anthropic_settings, method):
        settings = anthropic_settings.model_copy(
            update={"default_model": "claude-haiku-5-5", "reasoning_effort": "high", "thinking": "adaptive"}
        )
        body = await _sent_request(settings, method, reasoning_effort="low", thinking="disabled")

        assert body["output_config"] == {"effort": "low"}
        assert body["thinking"] == {"type": "disabled"}

    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    async def test_none_arguments_keep_the_global_settings(self, anthropic_settings, method):
        settings = anthropic_settings.model_copy(
            update={"default_model": "claude-haiku-5-5", "reasoning_effort": "high", "thinking": "adaptive"}
        )
        body = await _sent_request(settings, method, reasoning_effort=None, thinking=None)

        assert body["output_config"] == {"effort": "high"}
        assert body["thinking"] == _DROP_BLOCK_THINKING

    async def test_empty_arguments_send_nothing_even_when_global_settings_are_set(self, anthropic_settings):
        """`""` means "send nothing" for this call; only None falls back to the global setting. The one thing
        sent anyway is the binding on a model that thinks by default (issue #358): it thinks either way."""
        settings = anthropic_settings.model_copy(
            update={"default_model": "claude-haiku-5-5", "reasoning_effort": "high", "thinking": "adaptive"}
        )
        body = await _sent_request(settings, reasoning_effort="", thinking="")

        assert body["model"] == "claude-haiku-5-5"
        assert "output_config" not in body
        assert body["thinking"] == _DROP_BLOCK_THINKING


# ── Block order within a response (issue #345, review round 1) ─────────────────

_SECOND_THOUGHT = "SECOND-THOUGHT-9c1d"
_SECOND_SIGNATURE = "SIG-9c1d-signature"
_INTERLEAVED_REPLY = (
    [
        sse.thinking(_THOUGHT, _SIGNATURE),
        sse.text("Checking."),
        sse.thinking(_SECOND_THOUGHT, _SECOND_SIGNATURE),
        sse.tool_use("toolu_1", "t", {"a": 1}),
    ],
    "tool_use",
)
_INTERLEAVED_API = [
    {"type": "thinking", "thinking": _THOUGHT, "signature": _SIGNATURE},
    {"type": "text", "text": "Checking."},
    {"type": "thinking", "thinking": _SECOND_THOUGHT, "signature": _SECOND_SIGNATURE},
    {"type": "tool_use", "id": "toolu_1", "name": "t", "input": {"a": 1}},
]


def _saved_as_the_agent_does(result) -> LLMMessage:
    return LLMMessage.from_response(result)


async def test_an_interleaved_response_is_replayed_in_the_order_it_was_generated(anthropic_settings):
    async with sse.ScriptedAnthropic(anthropic_settings, [_INTERLEAVED_REPLY]) as llm:
        result = await llm.provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])
    sent = await _sent_messages(
        anthropic_settings,
        [
            LLMMessage(role=MessageRole.USER, content="hi"),
            _saved_as_the_agent_does(result),
            LLMMessage(role=MessageRole.TOOL_RESULT, content="42", tool_call_id="toolu_1"),
        ],
    )

    assert sent[1] == {"role": "assistant", "content": _INTERLEAVED_API}


async def test_a_response_without_thinking_still_records_its_raw_output(anthropic_settings):
    """#345 recorded the block order only for a response with thinking; every response keeps its raw output now (D9)."""
    async with sse.ScriptedAnthropic(anthropic_settings, [([sse.text("Hello!")], "end_turn")]) as llm:
        result = await llm.provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])

    assert result.raw == [{"type": "text", "text": "Hello!"}]


async def test_a_text_reply_with_thinking_in_the_middle_is_replayed_in_order(anthropic_settings):
    reply = ([sse.text("One."), sse.thinking(_THOUGHT, _SIGNATURE), sse.text("Two.")], "end_turn")
    async with sse.ScriptedAnthropic(anthropic_settings, [reply]) as llm:
        result = await llm.provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])
    sent = await _sent_messages(
        anthropic_settings,
        [
            LLMMessage(role=MessageRole.USER, content="hi"),
            _saved_as_the_agent_does(result),
            LLMMessage(role=MessageRole.USER, content="again"),
        ],
    )

    assert sent[1]["content"] == [
        {"type": "text", "text": "One."},
        {"type": "thinking", "thinking": _THOUGHT, "signature": _SIGNATURE},
        {"type": "text", "text": "Two."},
    ]


async def test_a_message_whose_tool_calls_changed_after_the_response_is_rebuilt_without_its_raw_output(
    anthropic_settings,
):
    """Pair repair may drop a tool call from a saved message: its raw output no longer describes it, so it
    is rebuilt from its content and tool calls (#345 rebuilt it with its thinking first; thinking is part of
    the raw output now, and goes with it)."""
    async with sse.ScriptedAnthropic(anthropic_settings, [_INTERLEAVED_REPLY]) as llm:
        result = await llm.provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])
    edited = _saved_as_the_agent_does(result)
    assert [b["type"] for b in edited.raw] == ["thinking", "text", "thinking", "tool_use"]  # precondition
    edited.tool_calls = [ToolCall(id="toolu_2", name="t", arguments={})]
    edited.content = "Edited."
    sent = await _sent_messages(
        anthropic_settings,
        [
            LLMMessage(role=MessageRole.USER, content="hi"),
            edited,
            LLMMessage(role=MessageRole.TOOL_RESULT, content="42", tool_call_id="toolu_2"),
        ],
    )

    assert sent[1]["content"] == [
        {"type": "text", "text": "Edited."},
        {"type": "tool_use", "id": "toolu_2", "name": "t", "input": {}},
    ]


async def test_merging_assistant_messages_never_moves_a_later_thinking_ahead_of_an_earlier_text(anthropic_settings):
    sent = await _sent_messages(
        anthropic_settings,
        [
            LLMMessage(role=MessageRole.USER, content="hi"),
            LLMMessage(role=MessageRole.ASSISTANT, content="One moment."),
            LLMMessage(
                role=MessageRole.ASSISTANT,
                content="Done.",
                raw=[*_THINKING_API, {"type": "text", "text": "Done."}],
                wire=_wire(anthropic_settings),
            ),
            LLMMessage(role=MessageRole.USER, content="again"),
        ],
    )

    assert sent[1] == {
        "role": "assistant",
        "content": [{"type": "text", "text": "One moment."}, *_THINKING_API, {"type": "text", "text": "Done."}],
    }


# ── Usage: every token type (issue #357) ──────────────────────────

_CACHED_USAGE = {
    "input_tokens": 36,
    "cache_creation_input_tokens": 27_659,
    "cache_creation": {"ephemeral_5m_input_tokens": 27_559, "ephemeral_1h_input_tokens": 100},
    "cache_read_input_tokens": 281_470,
}


async def _usage_of(settings, method: str, usage: dict) -> TokenUsage:
    """The usage one scripted response carrying `usage` parses to, via `method`."""
    async with sse.ScriptedAnthropic(settings, [([sse.text("ok")], "end_turn", usage)]) as llm:
        if method == "complete":
            response = await llm.provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])
        else:
            events = [e async for e in llm.provider.stream_turn([LLMMessage(role=MessageRole.USER, content="hi")])]
            response = events[-1].response
    return response.usage


@pytest.mark.parametrize("method", ["complete", "stream_turn"])
async def test_both_paths_split_cache_writes_by_ttl(anthropic_settings, method):
    expected = TokenUsage(
        input_tokens=36,
        cache_write_5m_tokens=27_559,
        cache_write_1h_tokens=100,
        cache_read_tokens=281_470,
        output_tokens=5,  # the scripted stream's message_delta
    )
    assert await _usage_of(anthropic_settings, method, _CACHED_USAGE) == expected


async def test_writes_without_a_ttl_breakdown_are_five_minute_writes(anthropic_settings):
    """The default TTL: an endpoint that reports only the total wrote 5-minute entries."""
    usage = {"input_tokens": 36, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 0}
    assert await _usage_of(anthropic_settings, "complete", usage) == TokenUsage(
        input_tokens=36, cache_write_5m_tokens=500, output_tokens=5
    )


# ── What the 2.x SDK changed: typed `input_transformations`, bearer keys, no tracing ──

_BINDING_SETTINGS = {"default_model": "claude-sonnet-5-5", "thinking": "adaptive"}  # binds, so the beta types answer
_DROP = {"type": "thinking_dropped", "path": "messages.1.content.0", "reason": "prefix_binding_mismatch"}
_ALLOWED = {"type": "thinking_mismatch_allowed", "path": "messages.3.content.0", "reason": "prefix_binding_mismatch"}


async def _drops(settings, *, message: dict | None = None, delta: dict | None = None) -> list[tuple[str, str]]:
    """(path, reason) of the thinking blocks the provider reports dropped for one scripted reply."""
    reply = ([sse.text("ok")], "end_turn", {}, message or {}, delta or {})
    async with sse.ScriptedAnthropic(settings, [reply]) as llm:
        response = await llm.provider.complete(_HI)
    assert llm.requests[0]["thinking"]["block_binding"]  # precondition: a request the API reports drops for
    return [(d.path, d.reason) for d in response.thinking_dropped]


class TestThinkingDropsOnTheBetaMessage:
    async def test_a_drop_the_api_reports_is_read(self, anthropic_settings):
        settings = anthropic_settings.model_copy(update=_BINDING_SETTINGS)

        drops = await _drops(settings, message={"input_transformations": [_DROP]})

        assert drops == [("messages.1.content.0", "prefix_binding_mismatch")]

    async def test_a_mismatch_the_api_allowed_is_not_a_drop(self, anthropic_settings):
        settings = anthropic_settings.model_copy(update=_BINDING_SETTINGS)

        drops = await _drops(settings, message={"input_transformations": [_ALLOWED, _DROP]})

        assert drops == [("messages.1.content.0", "prefix_binding_mismatch")]

    async def test_a_drop_on_the_closing_message_delta_is_read_too(self, anthropic_settings):
        settings = anthropic_settings.model_copy(update=_BINDING_SETTINGS)

        drops = await _drops(settings, delta={"input_transformations": [_DROP]})

        assert drops == [("messages.1.content.0", "prefix_binding_mismatch")]

    async def test_an_entry_of_a_kind_pincer_does_not_know_is_ignored(self, anthropic_settings):
        settings = anthropic_settings.model_copy(update=_BINDING_SETTINGS)
        unknown = {"type": "not_a_kind_pincer_knows", "path": "messages.5.content.0", "reason": "whatever"}

        drops = await _drops(settings, message={"input_transformations": [unknown]})

        assert drops == []


class TestOneBearerCredential:
    """The provider's own client construction (the SDK's real client, only its transport replaced)."""

    @staticmethod
    def _install(monkeypatch) -> list[Any]:
        """Replace `AsyncAnthropic` in the provider module by the real class wearing a recording transport."""
        import httpx2
        from anthropic import AsyncAnthropic

        seen: list[Any] = []

        def handle(request: httpx2.Request) -> httpx2.Response:
            seen.append(request)
            return httpx2.Response(
                200, headers={"content-type": "text/event-stream"}, content=sse.sse_body([sse.text("ok")], "end_turn")
            )

        def build(**kwargs: Any) -> AsyncAnthropic:
            return AsyncAnthropic(**kwargs, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)))

        monkeypatch.setattr(f"{MODULE}.AsyncAnthropic", build)
        # credentials a developer's shell may hold: an explicit key must win, and be the only one sent
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "decoy-token-from-the-environment")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        return seen

    @pytest.mark.parametrize("compatible", [False, True])
    async def test_the_configured_key_is_sent_as_the_only_credential_and_as_a_bearer_token(
        self, anthropic_settings, monkeypatch, compatible
    ):
        from pincer.llm.anthropic_common import AnthropicCompatibleProvider

        seen = self._install(monkeypatch)
        settings = anthropic_settings.model_copy(
            update={
                "anthropic_api_key": SecretStr("sk-ant-the-key"),
                "anthropic_compatible_provider": "my-claude",
                "anthropic_compatible_base_url": "https://proxy.example/v1",
                "anthropic_compatible_api_key": SecretStr("proxy-the-key"),
            }
        )
        provider = AnthropicCompatibleProvider(settings, "my-claude" if compatible else "anthropic")
        await provider.complete(_HI)
        await provider.close()

        assert len(seen) == 1  # precondition: a request went out
        headers = seen[0].headers
        expected = "proxy-the-key" if compatible else "sk-ant-the-key"
        assert headers["authorization"] == f"Bearer {expected}"
        assert "x-api-key" not in headers
        assert headers["anthropic-version"] == "2026-10-21"

    async def test_a_compatible_endpoint_without_a_key_gets_the_placeholder_as_a_bearer_token(
        self, anthropic_settings, monkeypatch
    ):
        from pincer.llm.anthropic_common import AnthropicCompatibleProvider

        seen = self._install(monkeypatch)
        settings = anthropic_settings.model_copy(
            update={
                "anthropic_compatible_provider": "my-claude",
                "anthropic_compatible_base_url": "https://proxy.example/v1",
                "anthropic_compatible_api_key": SecretStr(""),
            }
        )
        provider = AnthropicCompatibleProvider(settings, "my-claude")
        await provider.complete(_HI)
        await provider.close()

        assert seen[0].headers["authorization"] == "Bearer none"
        assert "x-api-key" not in seen[0].headers

    # What the SDK reads from ANTHROPIC_CUSTOM_HEADERS: a credential line replaced the explicit key (2.x reads it)
    _AMBIENT = "Authorization: Bearer decoy-custom\nX-Api-Key: decoy-custom-key\nX-Custom: kept"

    @pytest.mark.parametrize("retries", [True, False], ids=["sdk-retries", "no-retry-copy"])
    @pytest.mark.parametrize("compatible", [False, True], ids=["anthropic", "compatible"])
    async def test_an_authorization_header_in_the_environment_never_replaces_the_key(
        self, anthropic_settings, monkeypatch, compatible, retries
    ):
        from pincer.llm.anthropic_common import AnthropicCompatibleProvider
        from pincer.llm.base import rate_limit_retries

        seen = self._install(monkeypatch)
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", self._AMBIENT)
        settings = anthropic_settings.model_copy(
            update={
                "anthropic_api_key": SecretStr("sk-ant-the-key"),
                "anthropic_compatible_provider": "my-claude",
                "anthropic_compatible_base_url": "https://proxy.example/v1",
                "anthropic_compatible_api_key": SecretStr("proxy-the-key"),
            }
        )
        provider = AnthropicCompatibleProvider(settings, "my-claude" if compatible else "anthropic")
        with rate_limit_retries(retries):
            await provider.complete(_HI)
        await provider.close()

        assert len(seen) == 1  # precondition: a request went out
        headers = seen[0].headers
        assert headers["x-custom"] == "kept"  # precondition: the SDK did read the variable
        expected = "proxy-the-key" if compatible else "sk-ant-the-key"
        assert headers.get_list("authorization") == [f"Bearer {expected}"]

    @pytest.mark.parametrize("compatible", [False, True], ids=["anthropic", "compatible"])
    async def test_an_x_api_key_header_in_the_environment_is_not_sent_either(
        self, anthropic_settings, monkeypatch, compatible
    ):
        from pincer.llm.anthropic_common import AnthropicCompatibleProvider

        seen = self._install(monkeypatch)
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", self._AMBIENT)
        settings = anthropic_settings.model_copy(
            update={
                "anthropic_compatible_provider": "my-claude",
                "anthropic_compatible_base_url": "https://proxy.example/v1",
                "anthropic_compatible_api_key": SecretStr("proxy-the-key"),
            }
        )
        provider = AnthropicCompatibleProvider(settings, "my-claude" if compatible else "anthropic")
        await provider.complete(_HI)
        await provider.close()

        assert len(seen) == 1
        assert seen[0].headers["x-custom"] == "kept"  # precondition: the SDK did read the variable
        assert "x-api-key" not in seen[0].headers

    async def test_a_request_made_inside_a_traced_span_carries_no_trace_context(self, anthropic_settings, monkeypatch):
        """With a tracer provider registered (the `telemetry` extra) the 2.x SDK would open a span per call and
        send `traceparent` to the endpoint. Pincer keeps the SDK's tracing off."""
        pytest.importorskip("opentelemetry.sdk.trace")
        from opentelemetry.sdk.trace import TracerProvider

        from pincer.llm.anthropic_common import AnthropicCompatibleProvider

        seen = self._install(monkeypatch)
        provider = AnthropicCompatibleProvider(anthropic_settings, "anthropic")
        with TracerProvider().get_tracer("test").start_as_current_span("outer") as span:
            assert span.get_span_context().is_valid  # precondition: a recording span is current
            await provider.complete(_HI)
        await provider.close()

        assert len(seen) == 1
        assert "traceparent" not in seen[0].headers


class TestXApiKeyHeader:
    """`PINCER_ANTHROPIC_COMPATIBLE_X_API_KEY_HEADER`: the provider's own client construction (the SDK's real
    client; its transport replaced by a mock that keeps the HTTP client's hooks and redirect following)."""

    _DECOYS = ("decoy-token-from-the-environment", "decoy-key-from-the-environment")

    @staticmethod
    def _install(monkeypatch, script: list[Any] | None = None) -> list[Any]:
        """Replace `AsyncAnthropic` in the provider module by the real class on a recording transport.
        `script` holds one handler per request (`request -> response`); without one every request is answered."""
        import httpx2
        from anthropic import AsyncAnthropic

        seen: list[Any] = []
        queue = list(script or [])

        def handle(request: httpx2.Request) -> httpx2.Response:
            seen.append(request)
            if queue:
                return queue.pop(0)(request)
            return _answer(request)

        def build(**kwargs: Any) -> AsyncAnthropic:
            # What the provider hands the SDK as its HTTP client contributes its hooks and its redirect rule,
            # the transport is the mock's
            made = kwargs.pop("http_client", None)
            options: dict[str, Any] = {}
            if made is not None:
                options = {
                    "event_hooks": made.event_hooks,
                    "auth": made.auth,
                    "follow_redirects": made.follow_redirects,
                }
            client = httpx2.AsyncClient(transport=httpx2.MockTransport(handle), **options)
            return AsyncAnthropic(**kwargs, http_client=client)

        monkeypatch.setattr(f"{MODULE}.AsyncAnthropic", build)
        # credentials a developer's shell may hold: an explicit key must win, and be the only one sent
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", TestXApiKeyHeader._DECOYS[0])
        monkeypatch.setenv("ANTHROPIC_API_KEY", TestXApiKeyHeader._DECOYS[1])
        return seen

    @staticmethod
    def _settings(
        anthropic_settings, *, flag: bool = True, key: str = "proxy-the-key", base_url: str = "https://proxy.example/v1"
    ):
        return anthropic_settings.model_copy(
            update={
                "anthropic_api_key": SecretStr("sk-ant-the-key"),
                "anthropic_compatible_provider": "my-claude",
                "anthropic_compatible_base_url": base_url,
                "anthropic_compatible_api_key": SecretStr(key),
                "anthropic_compatible_x_api_key_header": flag,
            }
        )

    @staticmethod
    async def _complete(settings, provider: str = "my-claude") -> None:
        from pincer.llm.anthropic_common import AnthropicCompatibleProvider

        llm = AnthropicCompatibleProvider(settings, provider)
        try:
            await llm.complete(_HI)
        finally:
            await llm.close()

    async def test_with_the_setting_on_the_key_goes_out_as_x_api_key_and_no_bearer(
        self, anthropic_settings, monkeypatch
    ):
        seen = self._install(monkeypatch)

        await self._complete(self._settings(anthropic_settings))

        assert len(seen) == 1  # precondition: a request went out
        headers = seen[0].headers
        assert headers.get("x-api-key") == "proxy-the-key"
        assert "authorization" not in headers
        assert not any(decoy in str(headers) for decoy in self._DECOYS)

    async def test_a_credential_in_the_environments_custom_headers_does_not_become_the_key_header(
        self, anthropic_settings, monkeypatch
    ):
        seen = self._install(monkeypatch)
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "Authorization: Bearer decoy-custom\nX-Api-Key: decoy-key")

        await self._complete(self._settings(anthropic_settings))

        assert len(seen) == 1  # precondition: a request went out
        headers = seen[0].headers
        assert headers.get_list("x-api-key") == ["proxy-the-key"]
        assert "authorization" not in headers

    async def test_the_built_in_anthropic_provider_ignores_the_setting(self, anthropic_settings, monkeypatch):
        seen = self._install(monkeypatch)

        await self._complete(self._settings(anthropic_settings), provider="anthropic")

        assert len(seen) == 1  # precondition: a request went out
        headers = seen[0].headers
        assert headers.get("authorization") == "Bearer sk-ant-the-key"
        assert "x-api-key" not in headers

    async def test_with_the_setting_off_the_key_goes_out_as_a_bearer_token(self, anthropic_settings, monkeypatch):
        seen = self._install(monkeypatch)
        settings = self._settings(anthropic_settings, flag=False)

        await self._complete(settings)

        assert settings.anthropic_compatible_x_api_key_header is False  # precondition: the setting is off
        assert len(seen) == 1
        assert seen[0].headers.get("authorization") == "Bearer proxy-the-key"
        assert "x-api-key" not in seen[0].headers

    async def test_a_keyless_endpoint_gets_the_placeholder_as_x_api_key(self, anthropic_settings, monkeypatch):
        seen = self._install(monkeypatch)

        await self._complete(self._settings(anthropic_settings, key=""))

        assert len(seen) == 1
        assert seen[0].headers.get("x-api-key") == "none"
        assert "authorization" not in seen[0].headers

    @staticmethod
    def _redirect(location: str):
        import httpx2

        return lambda request: httpx2.Response(307, headers={"location": location})

    @staticmethod
    def _credentials(request: Any) -> tuple[str, str | None, str | None]:
        return (request.url.host, request.headers.get("x-api-key"), request.headers.get("authorization"))

    async def test_a_redirect_to_another_origin_does_not_carry_the_key_and_it_does_not_come_back(
        self, anthropic_settings, monkeypatch
    ):
        """The HTTP layer strips an Authorization header when a redirect leaves the origin but copies any other,
        so a key in X-Api-Key would follow the redirect to the other host."""
        seen = self._install(
            monkeypatch,
            [
                self._redirect("https://other.example/v1/messages"),
                self._redirect("https://proxy.example/again/v1/messages"),
            ],
        )

        await self._complete(self._settings(anthropic_settings))

        assert [self._credentials(r) for r in seen] == [
            ("proxy.example", "proxy-the-key", None),
            ("other.example", None, None),
            ("proxy.example", None, None),
        ]

    @pytest.mark.parametrize(
        "base_url", ["http://proxy.example/v1", "http://proxy.example:443/v1"], ids=["port-80", "port-443"]
    )
    async def test_an_upgrade_to_https_on_the_same_host_does_not_carry_the_key(
        self, anthropic_settings, monkeypatch, base_url
    ):
        """Same scheme only, on purpose (it fails safe): an `http` base URL that redirects to `https` on one host
        is another origin, so the second hop goes without the key, also when both hops use one port number. The
        base URL to configure is the `https` one."""
        seen = self._install(monkeypatch, [self._redirect("https://proxy.example/v1/v1/messages")])

        await self._complete(self._settings(anthropic_settings, base_url=base_url))

        assert [(r.url.scheme, *self._credentials(r)) for r in seen] == [
            ("http", "proxy.example", "proxy-the-key", None),
            ("https", "proxy.example", None, None),
        ]

    @pytest.mark.parametrize(
        "base_url", ["https://proxy.example/v1", "https://proxy.example:443/v1", "HTTPS://Proxy.Example/v1"]
    )
    async def test_a_redirect_within_the_origin_keeps_the_key(self, anthropic_settings, monkeypatch, base_url):
        """Whatever way the configured URL spells its origin (default port, letter case)."""
        seen = self._install(monkeypatch, [self._redirect("https://proxy.example/elsewhere/v1/messages")])

        await self._complete(self._settings(anthropic_settings, base_url=base_url))

        assert [self._credentials(r) for r in seen] == [
            ("proxy.example", "proxy-the-key", None),
            ("proxy.example", "proxy-the-key", None),
        ]

    async def test_an_internationalised_host_is_the_endpoints_origin_as_httpx_spells_it(
        self, anthropic_settings, monkeypatch
    ):
        """The request URL the hook sees is the normalised one (`https://xn--bcher-kva.example/...`): the configured
        host must be compared in that spelling, or the key is dropped on the endpoint's own first request."""
        seen = self._install(monkeypatch, [self._redirect("https://bücher.example/elsewhere/v1/messages")])

        await self._complete(self._settings(anthropic_settings, base_url="https://bücher.example/v1"))

        assert [self._credentials(r) for r in seen] == [
            ("bücher.example", "proxy-the-key", None),
            ("bücher.example", "proxy-the-key", None),
        ]

    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    @pytest.mark.parametrize("retrying", [True, False], ids=["sdk-retries", "no-retry-copy"])
    async def test_every_attempt_and_the_no_retry_copy_of_the_client_send_the_key_header(
        self, anthropic_settings, monkeypatch, method, retrying
    ):
        """An SDK retry sends a new request, and the router's `rate_limit_retries(False)` sends through
        `with_options(max_retries=0)`, a copy of the client: both go through the same HTTP client and its hook."""
        import httpx2

        from pincer.llm.anthropic_common import AnthropicCompatibleProvider
        from pincer.llm.base import rate_limit_attempts, rate_limit_retries

        overloaded = lambda request: httpx2.Response(  # noqa: E731
            500, headers={"retry-after-ms": "1"}, json={"type": "error", "error": {"type": "api_error", "message": "x"}}
        )
        seen = self._install(monkeypatch, [overloaded] if retrying else [])
        provider = AnthropicCompatibleProvider(self._settings(anthropic_settings), "my-claude")
        try:
            with rate_limit_retries(retrying):
                assert (rate_limit_attempts() > 1) is retrying  # precondition: the path under test is taken
                if method == "complete":
                    await provider.complete(_HI)
                else:
                    _ = [e async for e in provider.stream_turn(_HI)]
        finally:
            await provider.close()

        assert len(seen) == (2 if retrying else 1)
        assert [(r.headers.get("x-api-key"), r.headers.get("authorization")) for r in seen] == [
            ("proxy-the-key", None)
        ] * len(seen)

    async def test_the_sdk_s_own_tracing_stays_off_with_the_setting_on(self, anthropic_settings, monkeypatch):
        pytest.importorskip("opentelemetry.sdk.trace")
        from opentelemetry.sdk.trace import TracerProvider

        seen = self._install(monkeypatch)
        with TracerProvider().get_tracer("test").start_as_current_span("outer") as span:
            assert span.get_span_context().is_valid  # precondition: a recording span is current
            await self._complete(self._settings(anthropic_settings))

        assert len(seen) == 1
        assert "traceparent" not in seen[0].headers


def _answer(request: Any) -> Any:
    import httpx2

    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, content=sse.sse_body([sse.text("ok")], "end_turn")
    )
