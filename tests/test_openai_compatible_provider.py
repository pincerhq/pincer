"""Tests for OpenAICompatibleProvider."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import openai as _openai
import pytest

from pincer.config.pricing import TokenUsage
from pincer.llm.base import LLMMessage, MessageRole

MODULE = "pincer.llm.openai_common"


def _make_chat_completion(content: str = "Hello!", model: str = "test-model"):
    message = MagicMock()
    message.content = content
    message.tool_calls = None

    choice = MagicMock()
    choice.message = message
    choice.finish_reason = "stop"

    usage = MagicMock()
    usage.prompt_tokens = 10
    usage.completion_tokens = 5

    response = MagicMock()
    response.choices = [choice]
    response.model = model
    response.usage = usage
    return response


def _make_stream_chunk(content: str | None):
    delta = MagicMock()
    delta.content = content
    choice = MagicMock()
    choice.delta = delta
    chunk = MagicMock()
    chunk.choices = [choice]
    return chunk


@pytest.fixture
def openai_settings():
    from pincer.config import Settings

    return Settings(
        openai_api_key="sk-test",  # type: ignore[arg-type]
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="openai",
        default_model="my-model",
        responses_api_providers=[],  # these tests are about Chat Completions
    )


@pytest.mark.asyncio
async def test_complete_returns_content(openai_settings):
    from pincer.llm.openai_common import OpenAICompatibleProvider

    fake_response = _make_chat_completion("Hi!")

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=fake_response)
        mock_client.close = AsyncMock()
        mock_cls.return_value = mock_client

        provider = OpenAICompatibleProvider(openai_settings, "openai")
        result = await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])

    assert result.content == "Hi!"
    assert result.input_tokens == 10
    assert result.output_tokens == 5
    assert result.provider == "openai"  # stamps the serving provider for cost attribution


def test_missing_openai_key_raises():
    from pincer.config import Settings
    from pincer.llm.openai_common import OpenAICompatibleProvider

    settings = Settings(
        anthropic_api_key="sk-ant",  # type: ignore[arg-type]  (some provider must be set)
        openai_api_key="",  # type: ignore[arg-type]
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="anthropic",
        default_model="gpt-4o",
        _env_file=None,  # type: ignore[call-arg]
    )
    with patch(f"{MODULE}.AsyncOpenAI"), pytest.raises(ValueError, match="PINCER_OPENAI_API_KEY"):
        OpenAICompatibleProvider(settings, "openai")


def test_claude_model_on_openai_wire_raises():
    from pincer.config import Settings
    from pincer.llm.openai_common import OpenAICompatibleProvider

    settings = Settings(
        openai_api_key="sk-test",  # type: ignore[arg-type]
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="openai",
        default_model="claude-sonnet-4-5-20250929",  # claude default with no openai_model
        _env_file=None,  # type: ignore[call-arg]
    )
    with patch(f"{MODULE}.AsyncOpenAI"), pytest.raises(ValueError, match="PINCER_OPENAI_MODEL"):
        OpenAICompatibleProvider(settings, "openai")


@pytest.mark.asyncio
async def test_well_known_openai_uses_key_and_base_url(openai_settings):
    from pincer.llm.openai_common import OpenAICompatibleProvider

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_cls.return_value = MagicMock()
        OpenAICompatibleProvider(openai_settings, "openai")

    kwargs = mock_cls.call_args.kwargs
    assert kwargs["api_key"] == "sk-test"
    assert kwargs["base_url"] == "https://api.openai.com/v1"


@pytest.mark.asyncio
async def test_compatible_uses_compatible_base_url_and_passthrough_model():
    from pincer.config import Settings
    from pincer.llm.openai_common import OpenAICompatibleProvider

    settings = Settings(
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="grok",
        default_model="grok-3",
        openai_compatible_provider="grok",
        openai_compatible_base_url="https://api.x.ai/v1",
        openai_compatible_api_key="xai-key",  # type: ignore[arg-type]
    )
    fake_response = _make_chat_completion(model="grok-3")

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=fake_response)
        mock_client.close = AsyncMock()
        mock_cls.return_value = mock_client

        provider = OpenAICompatibleProvider(settings, "grok")
        await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])

    init_kwargs = mock_cls.call_args.kwargs
    assert init_kwargs["base_url"] == "https://api.x.ai/v1"
    assert init_kwargs["api_key"] == "xai-key"
    # model passed straight through — no remapping
    assert mock_client.chat.completions.create.call_args.kwargs["model"] == "grok-3"


@pytest.mark.asyncio
async def test_per_provider_model_overrides_default():
    """A compatible endpoint uses its own model, not the primary's default_model."""
    from pincer.config import Settings
    from pincer.llm.openai_common import OpenAICompatibleProvider

    settings = Settings(
        anthropic_api_key="sk-ant",  # type: ignore[arg-type]
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="anthropic",
        default_model="claude-sonnet-4-5-20250929",  # primary's model
        openai_compatible_provider="ollama",
        openai_compatible_base_url="http://localhost:11434/v1",
        openai_compatible_model="llama3.2",  # failover's own model
        _env_file=None,  # type: ignore[call-arg]
    )
    fake_response = _make_chat_completion(model="llama3.2")

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=fake_response)
        mock_cls.return_value = mock_client

        provider = OpenAICompatibleProvider(settings, "ollama")
        await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])

    # uses the compatible endpoint's model, NOT default_model (claude-…)
    assert mock_client.chat.completions.create.call_args.kwargs["model"] == "llama3.2"


@pytest.mark.asyncio
async def test_well_known_openai_model_override():
    from pincer.config import Settings
    from pincer.llm.openai_common import OpenAICompatibleProvider

    settings = Settings(
        openai_api_key="sk-test",  # type: ignore[arg-type]
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="anthropic",
        anthropic_api_key="sk-ant",  # type: ignore[arg-type]
        default_model="claude-sonnet-4-5-20250929",
        openai_model="gpt-4o",
        _env_file=None,  # type: ignore[call-arg]
    )
    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_cls.return_value = MagicMock()
        provider = OpenAICompatibleProvider(settings, "openai")

    assert provider._default_model == "gpt-4o"


@pytest.mark.asyncio
async def test_compatible_empty_key_uses_placeholder():
    from pincer.config import Settings
    from pincer.llm.openai_common import OpenAICompatibleProvider

    settings = Settings(
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="ollama",
        default_model="llama3.2",
        openai_compatible_provider="ollama",
        openai_compatible_base_url="http://localhost:11434/v1",
    )

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_cls.return_value = MagicMock()
        OpenAICompatibleProvider(settings, "ollama")

    assert mock_cls.call_args.kwargs["api_key"] == "none"


@pytest.mark.asyncio
async def test_complete_converts_complex_messages(openai_settings):
    from pincer.llm.base import ImageContent, ToolCall
    from pincer.llm.openai_common import OpenAICompatibleProvider

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=_make_chat_completion())
        mock_cls.return_value = mock_client

        provider = OpenAICompatibleProvider(openai_settings, "openai")
        messages = [
            LLMMessage(role=MessageRole.SYSTEM, content="sys"),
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
            LLMMessage(role=MessageRole.TOOL_RESULT, content="res", tool_call_id="t1"),
        ]
        await provider.complete(messages, system="top-system")

    sent = mock_client.chat.completions.create.call_args.kwargs["messages"]
    assert sent[0] == {"role": "system", "content": "top-system"}
    roles = [m["role"] for m in sent]
    assert "tool" in roles and "assistant" in roles


@pytest.mark.asyncio
async def test_complete_parses_tool_calls(openai_settings):
    import json

    from pincer.llm.openai_common import OpenAICompatibleProvider

    tc = MagicMock()
    tc.id = "call_1"
    tc.type = "function"
    tc.function.name = "search"
    tc.function.arguments = json.dumps({"q": "x"})

    message = MagicMock()
    message.content = None
    message.tool_calls = [tc]
    choice = MagicMock()
    choice.message = message
    choice.finish_reason = "tool_calls"
    usage = MagicMock()
    usage.prompt_tokens = 1
    usage.completion_tokens = 1
    response = MagicMock()
    response.choices = [choice]
    response.model = "my-model"
    response.usage = usage

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=response)
        mock_cls.return_value = mock_client

        provider = OpenAICompatibleProvider(openai_settings, "openai")
        result = await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])

    assert result.has_tool_calls
    assert result.tool_calls[0].name == "search"
    assert result.tool_calls[0].arguments == {"q": "x"}


@pytest.mark.asyncio
async def test_complete_reports_length_stop_as_max_tokens(openai_settings):
    """OpenAI's `length` is the same cut-off as Anthropic's `max_tokens` (issue #345)."""
    from pincer.llm.openai_common import OpenAICompatibleProvider

    fake_response = _make_chat_completion("A long answer that got cut o")
    fake_response.choices[0].finish_reason = "length"

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(return_value=fake_response)
        mock_cls.return_value = mock_client

        provider = OpenAICompatibleProvider(openai_settings, "openai")
        result = await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])

    assert result.stop_reason == "max_tokens"
    assert result.truncated


@pytest.mark.asyncio
async def test_connection_error_includes_provider_name(openai_settings):
    import openai

    from pincer.exceptions import LLMError
    from pincer.llm.openai_common import OpenAICompatibleProvider

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(side_effect=openai.APIConnectionError(request=MagicMock()))
        mock_client.close = AsyncMock()
        mock_cls.return_value = mock_client

        provider = OpenAICompatibleProvider(openai_settings, "openai")
        with pytest.raises(LLMError, match="connection error"):
            await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])


@pytest.mark.asyncio
async def test_complete_api_status_error(openai_settings):
    from pincer.exceptions import LLMError
    from pincer.llm.openai_common import OpenAICompatibleProvider

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(
            side_effect=_openai.APIStatusError("bad request", response=MagicMock(status_code=400), body={})
        )
        mock_client.close = AsyncMock()
        mock_cls.return_value = mock_client

        provider = OpenAICompatibleProvider(openai_settings, "openai")
        with pytest.raises(LLMError, match="400"):
            await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])


def _make_async_iterable(chunks):
    """Return a coroutine that when awaited yields chunks as an async iterable."""

    async def _gen():
        for c in chunks:
            yield c

    async def _create(**kwargs):
        return _gen()

    return _create


@pytest.mark.asyncio
async def test_stream_turn_with_tools(openai_settings):
    from pincer.llm.openai_common import OpenAICompatibleProvider

    chunks = [_make_stream_chunk("ok")]

    async def _gen():
        for c in chunks:
            yield c

    async def _create_with_tools_check(**kwargs):
        assert "tools" in kwargs
        return _gen()

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_client = MagicMock()
        mock_client.chat.completions.create = _create_with_tools_check
        mock_client.close = AsyncMock()
        mock_cls.return_value = mock_client

        provider = OpenAICompatibleProvider(openai_settings, "openai")
        tools = [{"name": "my_tool", "description": "a tool", "input_schema": {"type": "object", "properties": {}}}]
        events = [e async for e in provider.stream_turn([LLMMessage(role=MessageRole.USER, content="hi")], tools=tools)]

    assert [e.text for e in events if e.response is None] == ["ok"]


def _rate_limited() -> _openai.RateLimitError:
    return _openai.RateLimitError("rate limited", response=MagicMock(status_code=429), body={})


async def _stream_into(events: list[Any], mocks: dict[str, Any], openai_settings: Any, *steps: Any) -> None:
    """One `stream_turn` whose n-th request is the n-th step: an exception `create` raises, or
    `(texts, then)`: chunks streaming `texts`, then raising `then` (None: the stream ends). Events
    are appended to `events` as they come; `mocks` gets "requests" (a count) and "sleep"."""
    from pincer.llm.openai_common import OpenAICompatibleProvider

    pending = list(steps)
    mocks["requests"] = 0

    async def _create(**kwargs):
        mocks["requests"] += 1
        step = pending.pop(0)
        if isinstance(step, Exception):
            raise step
        texts, then = step

        async def _gen():
            for text in texts:
                yield _make_stream_chunk(text)
            if then is not None:
                raise then

        return _gen()

    with (
        patch(f"{MODULE}.AsyncOpenAI") as mock_cls,
        patch(f"{MODULE}.asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        mocks["sleep"] = sleep
        mock_client = MagicMock()
        mock_client.chat.completions.create = _create
        mock_client.close = AsyncMock()
        mock_cls.return_value = mock_client
        provider = OpenAICompatibleProvider(openai_settings, "openai")
        async for event in provider.stream_turn([LLMMessage(role=MessageRole.USER, content="hi")]):
            events.append(event)


@pytest.mark.asyncio
async def test_stream_turn_retries_a_rate_limit_before_its_first_event(openai_settings):
    """Nothing has streamed yet, so asking again is safe: the same policy as complete()."""
    events: list[Any] = []
    mocks: dict[str, Any] = {}
    await _stream_into(events, mocks, openai_settings, _rate_limited(), (["after retry"], None))

    assert [e.text for e in events if e.response is None] == ["after retry"]
    assert events[-1].response.content == "after retry"
    assert mocks["requests"] == 2
    assert [c.args for c in mocks["sleep"].await_args_list] == [(5.0,)]


@pytest.mark.asyncio
async def test_stream_turn_never_retries_a_rate_limit_after_its_first_event(openai_settings):
    """The caller already has "Hel": asking again would stream it twice."""
    from pincer.exceptions import LLMRateLimitError

    events: list[Any] = []
    mocks: dict[str, Any] = {}
    with pytest.raises(LLMRateLimitError):
        await _stream_into(events, mocks, openai_settings, (["Hel"], _rate_limited()), (["Hello"], None))

    assert [e.text for e in events] == ["Hel"]
    assert mocks["requests"] == 1
    mocks["sleep"].assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_turn_rate_limit_error(openai_settings):
    """Three attempts in all, waiting 5 s then 10 s between them, as complete() does."""
    from pincer.exceptions import LLMRateLimitError

    mocks: dict[str, Any] = {}
    with pytest.raises(LLMRateLimitError):
        await _stream_into([], mocks, openai_settings, *(_rate_limited() for _ in range(3)))

    assert mocks["requests"] == 3
    assert [c.args for c in mocks["sleep"].await_args_list] == [(5.0,), (10.0,)]


@pytest.mark.asyncio
async def test_stream_turn_api_status_error(openai_settings):
    from pincer.exceptions import LLMError
    from pincer.llm.openai_common import OpenAICompatibleProvider

    async def _raise(**kwargs):
        raise _openai.APIStatusError("server error", response=MagicMock(status_code=500), body={})

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls:
        mock_client = MagicMock()
        mock_client.chat.completions.create = _raise
        mock_client.close = AsyncMock()
        mock_cls.return_value = mock_client

        provider = OpenAICompatibleProvider(openai_settings, "openai")
        with pytest.raises(LLMError, match="500"):
            async for _ in provider.stream_turn([LLMMessage(role=MessageRole.USER, content="hi")]):
                pass


@pytest.mark.asyncio
async def test_retry_on_rate_limit_exhausted(openai_settings):
    from pincer.exceptions import LLMRateLimitError
    from pincer.llm.openai_common import OpenAICompatibleProvider

    call_count = 0

    async def _always_rate_limit(**kwargs):
        nonlocal call_count
        call_count += 1
        raise _openai.RateLimitError("rate limited", response=MagicMock(status_code=429), body={})

    with patch(f"{MODULE}.AsyncOpenAI") as mock_cls, patch(f"{MODULE}.asyncio.sleep", new_callable=AsyncMock):
        mock_client = MagicMock()
        mock_client.chat.completions.create = _always_rate_limit
        mock_client.close = AsyncMock()
        mock_cls.return_value = mock_client

        provider = OpenAICompatibleProvider(openai_settings, "openai")
        with pytest.raises(LLMRateLimitError):
            await provider.complete([LLMMessage(role=MessageRole.USER, content="hi")])

    assert call_count == 3  # max_retries=3


# ── stream_turn: tool-delta assembly + reasoning-model kwargs (Sprint 5) ──


class TestStreamTurn:
    def _provider(self):
        from unittest.mock import MagicMock, patch

        from pincer.config import Settings
        from pincer.llm.openai_common import OpenAICompatibleProvider

        settings = Settings(
            anthropic_api_key="sk-ant-test",  # satisfies at-least-one-provider
            openai_api_key="sk-oai-test",
            telegram_bot_token="123456:TEST",
            openai_model="gpt-4o-mini",
            responses_api_providers=[],  # these tests are about Chat Completions
        )
        with patch("pincer.llm.openai_common.AsyncOpenAI") as mock_cls:
            mock_cls.return_value = MagicMock()
            return OpenAICompatibleProvider(settings, "openai")

    def _chunk(self, content=None, tool_delta=None, finish=None, usage=None):
        from unittest.mock import MagicMock

        chunk = MagicMock()
        chunk.model = "gpt-5-mini"
        chunk.usage = usage
        if content is None and tool_delta is None and finish is None:
            chunk.choices = []
            return chunk
        choice = MagicMock()
        choice.finish_reason = finish
        delta = MagicMock()
        delta.content = content
        delta.tool_calls = tool_delta
        choice.delta = delta
        chunk.choices = [choice]
        return chunk

    def _tool_delta(self, index, id=None, name=None, arguments=None):
        from unittest.mock import MagicMock

        tc = MagicMock()
        tc.index = index
        tc.id = id
        tc.function = MagicMock()
        tc.function.name = name
        tc.function.arguments = arguments
        return tc

    async def test_text_then_final_response(self):
        from unittest.mock import AsyncMock, MagicMock

        provider = self._provider()
        usage = MagicMock(prompt_tokens=100, completion_tokens=12)
        chunks = [self._chunk(content="Hello "), self._chunk(content="there."), self._chunk(finish="stop", usage=usage)]

        async def fake_stream(**kwargs):
            for c in chunks:
                yield c

        provider._set_client(MagicMock())
        provider._client.chat.completions.create = AsyncMock(side_effect=lambda **kw: fake_stream(**kw))

        events = [e async for e in provider.stream_turn(messages=[], max_tokens=150)]
        texts = [e.text for e in events if e.response is None]
        assert texts == ["Hello ", "there."]
        final = events[-1].response
        assert final.content == "Hello there."
        assert final.input_tokens == 100
        assert final.provider == "openai"

    async def test_tool_call_deltas_assembled(self):
        from unittest.mock import AsyncMock, MagicMock

        provider = self._provider()
        chunks = [
            self._chunk(tool_delta=[self._tool_delta(0, id="call_1", name="calendar_today", arguments='{"da')]),
            self._chunk(tool_delta=[self._tool_delta(0, arguments='y": "mon"}')]),
            self._chunk(finish="tool_calls"),
        ]

        async def fake_stream(**kwargs):
            for c in chunks:
                yield c

        provider._set_client(MagicMock())
        provider._client.chat.completions.create = AsyncMock(side_effect=lambda **kw: fake_stream(**kw))

        events = [e async for e in provider.stream_turn(messages=[])]
        final = events[-1].response
        assert len(final.tool_calls) == 1
        assert final.tool_calls[0].id == "call_1"
        assert final.tool_calls[0].name == "calendar_today"
        assert final.tool_calls[0].arguments == {"day": "mon"}
        assert final.stop_reason == "tool_calls"

    async def _sent_kwargs(self, provider, method, **call_kwargs):
        from unittest.mock import AsyncMock, MagicMock

        async def fake_stream(**kwargs):
            yield self._chunk(content="ok, done here now", finish="stop")

        if method == "complete":
            create = AsyncMock(return_value=_make_chat_completion())
        else:
            create = AsyncMock(side_effect=lambda **kw: fake_stream(**kw))
        provider._set_client(MagicMock())
        provider._client.chat.completions.create = create

        if method == "complete":
            await provider.complete(messages=[], **call_kwargs)
        else:
            _ = [e async for e in getattr(provider, method)(messages=[], **call_kwargs)]
        return create.call_args.kwargs

    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    @pytest.mark.parametrize("model", ["gpt-5-mini", "o3-mini", "gpt-6-luna", "gpt-6.1-sol"])
    async def test_reasoning_model_kwargs_normalized(self, method, model):
        provider = self._provider()
        kwargs = await self._sent_kwargs(provider, method, model=model, max_tokens=150, temperature=0.5)
        assert kwargs["max_completion_tokens"] == 150
        assert "max_tokens" not in kwargs
        assert "temperature" not in kwargs  # reasoning models accept only default

    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    @pytest.mark.parametrize("model", ["gpt-4o-mini", "grok-3"])
    async def test_non_reasoning_model_kwargs_untouched(self, method, model):
        provider = self._provider()
        kwargs = await self._sent_kwargs(provider, method, model=model, max_tokens=150, temperature=0)
        assert kwargs["max_tokens"] == 150
        assert "max_completion_tokens" not in kwargs
        assert kwargs["temperature"] == 0

    async def test_stream_flags_set_by_caller(self):
        provider = self._provider()
        assert "stream" not in await self._sent_kwargs(provider, "complete")
        kwargs = await self._sent_kwargs(provider, "stream_turn")
        assert kwargs["stream"] is True and kwargs["stream_options"] == {"include_usage": True}


def test_history_conversion_ignores_the_raw_output_of_another_provider():
    """Raw output (thinking included) is Anthropic's; an OpenAI-wire request carries none of it (#345, #358)."""
    from pincer.llm.base import ToolCall
    from pincer.llm.openai_common import convert_messages_to_openai

    def history(raw: list[dict], wire: str) -> list[LLMMessage]:
        return [
            LLMMessage(role=MessageRole.USER, content="hi"),
            LLMMessage(
                role=MessageRole.ASSISTANT,
                content="Checking.",
                tool_calls=[ToolCall(id="call_1", name="t", arguments={})],
                raw=raw,
                wire=wire,
            ),
            LLMMessage(role=MessageRole.TOOL_RESULT, content="42", tool_call_id="call_1"),
            LLMMessage(role=MessageRole.ASSISTANT, content="Done.", raw=raw, wire=wire),
        ]

    raw = [
        {"type": "thinking", "thinking": "SECRET-THOUGHT-7f3a", "signature": "SIG-7f3a"},
        {"type": "redacted_thinking", "data": "REDACTED-7f3a"},
    ]
    converted = convert_messages_to_openai(history(raw, "anthropic:claude-haiku-5-5"), system="sys")

    assert converted == convert_messages_to_openai(history([], ""), system="sys")
    assert "7f3a" not in repr(converted)


# ── Effort and thinking settings (issue #345) ─────────────────────

_HI = [LLMMessage(role=MessageRole.USER, content="hi")]
_COMPLETION = {
    "id": "c",
    "object": "chat.completion",
    "created": 0,
    "model": "x",
    "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
_CHUNK = {
    "id": "c",
    "object": "chat.completion.chunk",
    "created": 0,
    "model": "x",
    "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
}


def _reasoning_settings(model: str, **update):
    """OpenAI settings with the effort/thinking fields pinned (the developer's env never leaks in)."""
    from pincer.config import Settings

    base = Settings(
        openai_api_key="sk-test",  # type: ignore[arg-type]
        telegram_bot_token="123456:TEST",  # type: ignore[arg-type]
        default_provider="openai",
        responses_api_providers=[],  # these tests are about Chat Completions
        _env_file=None,  # type: ignore[call-arg]
    )
    return base.model_copy(update={"openai_model": model, "reasoning_effort": "", "thinking": "", **update})


async def _sent_body(settings, method: str = "complete", **call_kwargs) -> dict:
    """The request body the provider really sends for one call of `method`."""
    import json

    import httpx
    from openai import AsyncOpenAI

    from pincer.llm.openai_common import OpenAICompatibleProvider

    bodies: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if body.get("stream"):
            sse = f"data: {json.dumps(_CHUNK)}\n\ndata: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())
        return httpx.Response(200, json=_COMPLETION)

    provider = OpenAICompatibleProvider(settings, "openai")
    await provider._client.close()
    provider._set_client(
        AsyncOpenAI(api_key="sk-test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    )
    try:
        if method == "complete":
            await provider.complete(_HI, **call_kwargs)
        else:
            _ = [e async for e in getattr(provider, method)(_HI, **call_kwargs)]
    finally:
        await provider.close()
    assert len(bodies) == 1
    return bodies[0]


class TestReasoningSettings:
    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    async def test_global_effort_reaches_the_request(self, method):
        body = await _sent_body(_reasoning_settings("gpt-5.4-mini", reasoning_effort="low"), method)

        assert body["model"] == "gpt-5.4-mini"
        assert body.get("reasoning_effort") == "low"

    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    async def test_per_call_effort_replaces_the_global_one_and_none_keeps_it(self, method):
        settings = _reasoning_settings("gpt-5.4-mini", reasoning_effort="high")

        replaced = await _sent_body(settings, method, reasoning_effort="low")
        kept = await _sent_body(settings, method, reasoning_effort=None)

        assert (replaced.get("reasoning_effort"), kept.get("reasoning_effort")) == ("low", "high")

    async def test_an_empty_per_call_effort_sends_nothing(self):
        """`""` is a value (send nothing), unlike None (use the global setting)."""
        settings = _reasoning_settings("gpt-5.4-mini", reasoning_effort="high", thinking="disabled")

        body = await _sent_body(settings, "stream_turn", reasoning_effort="", thinking="")

        assert body["model"] == "gpt-5.4-mini"
        assert "reasoning_effort" not in body

    async def test_disabled_turns_reasoning_off_on_gpt_5_1(self):
        body = await _sent_body(_reasoning_settings("gpt-5.1", thinking="disabled"), "complete")

        assert body.get("reasoning_effort") == "none"

    async def test_a_dropped_setting_warns_once_per_model_and_value(self, caplog):
        import logging

        caplog.set_level(logging.DEBUG, logger="pincer.llm.model_params")
        settings = _reasoning_settings("deploy-warn-once-345", reasoning_effort="low")  # unique: the log is global

        for _ in range(2):
            assert "reasoning_effort" not in await _sent_body(settings, "complete")

        lines = [
            r.levelno
            for r in caplog.records
            if r.getMessage() == "Not sending reasoning_effort=low to deploy-warn-once-345: unrecognised model"
        ]
        assert lines == [logging.WARNING, logging.DEBUG]

    async def test_empty_settings_on_an_unrecognised_model_log_nothing(self, caplog):
        import logging

        caplog.set_level(logging.DEBUG, logger="pincer.llm.model_params")

        body = await _sent_body(_reasoning_settings("deploy-benign-345"), "complete")

        assert body["model"] == "deploy-benign-345"
        assert "reasoning_effort" not in body
        assert not [r for r in caplog.records if "Not sending" in r.getMessage()]


# ── Usage: every token type (issue #357) ──────────────────────────


async def _usage_of(method: str, usage: dict) -> TokenUsage:
    """The usage a real response carrying `usage` (OpenAI's JSON) parses to."""
    import json

    import httpx
    from openai import AsyncOpenAI

    from pincer.llm.openai_common import OpenAICompatibleProvider

    def handle(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("stream"):
            last = {**_CHUNK, "choices": [], "usage": usage}
            sse = f"data: {json.dumps(_CHUNK)}\n\ndata: {json.dumps(last)}\n\ndata: [DONE]\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())
        return httpx.Response(200, json={**_COMPLETION, "usage": usage})

    provider = OpenAICompatibleProvider(_reasoning_settings("gpt-5.4-mini"), "openai")
    await provider._client.close()
    provider._set_client(
        AsyncOpenAI(api_key="sk-test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    )
    try:
        if method == "complete":
            response = await provider.complete(_HI)
        else:
            response = [e async for e in provider.stream_turn(_HI)][-1].response
    finally:
        await provider.close()
    return response.usage


@pytest.mark.parametrize("method", ["complete", "stream_turn"])
@pytest.mark.parametrize(
    ("details", "expected"),
    [
        # cached input is read from the cache, not uncached input
        ({"cached_tokens": 800}, TokenUsage(input_tokens=200, cache_read_tokens=800, output_tokens=50)),
        # Azure reports writes (gpt-6) beside the cached count; they are stored as 5-minute writes
        (
            {"cached_tokens": 600, "cache_write_tokens": 300},
            TokenUsage(input_tokens=100, cache_write_5m_tokens=300, cache_read_tokens=600, output_tokens=50),
        ),
        # no details at all: the whole prompt is uncached
        (None, TokenUsage(input_tokens=1_000, output_tokens=50)),
    ],
)
async def test_the_prompt_is_split_into_uncached_input_and_cache_tokens(method, details, expected):
    usage = {"prompt_tokens": 1_000, "completion_tokens": 50, "total_tokens": 1_050}
    if details is not None:
        usage["prompt_tokens_details"] = details
    assert await _usage_of(method, usage) == expected


# One function tool: gpt-6 on Chat Completions takes it only at reasoning_effort "none"
# (live probe on Azure OpenAI, 2026-11-09: no effort or "low" -> 400, "none" -> 200).
_WEATHER_TOOL = [
    {
        "name": "get_weather",
        "description": "Weather for a city",
        "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    }
]


class TestGpt6Family:
    @pytest.mark.parametrize("method", ["complete", "stream_turn"])
    async def test_a_tool_turn_with_no_effort_sends_none(self, method):
        body = await _sent_body(_reasoning_settings("gpt-6.1-terra"), method, tools=_WEATHER_TOOL)

        assert body["model"] == "gpt-6.1-terra"
        assert body["reasoning_effort"] == "none"
        assert body["max_completion_tokens"] == 8192
        assert "temperature" not in body
        assert "max_tokens" not in body

    async def test_a_turn_without_tools_and_no_effort_sends_nothing(self):
        """The summary call: no tools, so the model reasons at its own default."""
        body = await _sent_body(_reasoning_settings("gpt-6.1-terra"), "complete")

        assert "reasoning_effort" not in body

    async def test_a_gpt_5_tool_turn_with_no_effort_still_sends_nothing(self):
        body = await _sent_body(_reasoning_settings("gpt-5.4-mini"), "complete", tools=_WEATHER_TOOL)

        assert "reasoning_effort" not in body

    async def test_a_per_call_default_on_a_tool_turn_sends_none(self):
        """Voice's `default` override arrives as "" (send nothing): with tools that is a 400, so none."""
        settings = _reasoning_settings("gpt-6.1-terra", reasoning_effort="high")

        body = await _sent_body(settings, "stream_turn", tools=_WEATHER_TOOL, reasoning_effort="", thinking="")

        assert body["reasoning_effort"] == "none"

    async def test_an_explicit_effort_is_sent_as_set(self):
        """The startup check refuses this for chat and voice; the leaf itself never rewrites it."""
        body = await _sent_body(_reasoning_settings("gpt-6.1-terra", reasoning_effort="high"), "complete")

        assert body["reasoning_effort"] == "high"

    async def test_thinking_disabled_sends_none_over_an_effort(self):
        settings = _reasoning_settings("gpt-6.1-terra", reasoning_effort="high", thinking="disabled")

        body = await _sent_body(settings, "complete", tools=_WEATHER_TOOL)

        assert body["reasoning_effort"] == "none"

    async def test_astra_has_no_off_level_so_a_tool_turn_sends_nothing(self):
        """No none to send; the startup check refuses astra for chat and voice."""
        body = await _sent_body(_reasoning_settings("gpt-6-astra"), "complete", tools=_WEATHER_TOOL)

        assert "reasoning_effort" not in body

    async def test_a_gpt_6_summary_model_sends_its_configured_effort(self, tmp_path):
        """A compaction summary sends no tools, so PINCER_SUMMARY_REASONING_EFFORT=high reaches the request,
        and the startup check lets it start (ruling Q13)."""
        import json

        import httpx
        from openai import AsyncOpenAI
        from pydantic import SecretStr

        from pincer.config.llm import call_effort, call_thinking
        from pincer.core.compaction import CompactionOutcome, Compactor, LastRequest
        from pincer.core.session import Session
        from pincer.llm.openai_common import OpenAICompatibleProvider
        from pincer.llm.pricing_check import pricing_problems

        settings = _reasoning_settings(
            "gpt-5-mini",
            summary_model="gpt-6.1-terra",
            summary_reasoning_effort="high",
            anthropic_api_key=SecretStr(""),  # the chat check covers openai only
            voice_enabled=False,
            voice_outbound_enabled=False,
        )
        rates = "input = 1.0\ncache_write = 1.0\ncache_write_1h = 1.0\ncache_read = 1.0\noutput = 1.0\n"
        (tmp_path / "pincer.toml").write_text(
            "".join(f'[pricing."{m}"]\n{rates}' for m in ("gpt-5-mini", "gpt-6.1-terra")), encoding="utf-8"
        )
        assert pricing_problems(settings, tmp_path) is None

        bodies: list[dict] = []

        def handle(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json=_COMPLETION)

        provider = OpenAICompatibleProvider(settings, "openai")
        await provider._client.close()
        provider._set_client(
            AsyncOpenAI(api_key="sk-test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
        )
        costs = AsyncMock()
        costs.budget_reached.return_value = False
        compactor = Compactor(
            provider,
            "gpt-6.1-terra",
            costs,
            AsyncMock(),
            AsyncMock(),
            provider="openai",
            is_free=False,
            at_tokens=80_000,
            to_tokens=50_000,
            reasoning_effort=call_effort(settings.summary_reasoning_effort),
            thinking=call_thinking(settings.summary_thinking),
        )
        session = Session(
            "s1", "u1", "test", messages=[LLMMessage(role=MessageRole.USER, content=f"m{i}") for i in range(6)]
        )
        try:
            last = LastRequest.measure(100_000, session.messages, overhead_chars=0)
            assert await compactor.compact(session, last) is CompactionOutcome.COMPACTED
        finally:
            await provider.close()

        [body] = bodies
        assert body["model"] == "gpt-6.1-terra"
        assert body["reasoning_effort"] == "high"
        assert "tools" not in body
