"""An error inside a Chat Completions stream becomes an `LLMError` (issue #432).

An HTTP 200 whose stream then sends an `{"error": ...}` chunk makes the openai SDK raise a plain
`APIError`; the provider turns it into an `LLMError` (retryable when its type or code is transient) or,
for a rate limit, into its usual 429 handling, so the router can fail over on it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from openai_wire import (
    OPENAI_SLEEP,
    RawStream,
    ScriptedOpenAI,
    chat_completions_settings,
    chat_error_chunk,
    chat_text_chunk,
    drain_stream,
)

from pincer.exceptions import LLMRateLimitError
from pincer.llm.base import RATE_LIMIT_ATTEMPTS, LLMMessage, MessageRole

_HI = [LLMMessage(role=MessageRole.USER, content="hi")]


@pytest.fixture
def chat_settings(settings):
    return chat_completions_settings(settings)


_ERRORS = {
    "OpenAI server_error": (chat_error_chunk("server_error"), True),
    "Azure ServiceUnavailable code": (chat_error_chunk(None, "ServiceUnavailable"), True),
    "overloaded_error": (chat_error_chunk("overloaded_error"), True),
    "a 503 code": (chat_error_chunk(None, "503"), True),
    "invalid_request_error": (chat_error_chunk("invalid_request_error"), False),
    "a 400 code": (chat_error_chunk("invalid_request_error", "400"), False),
}


@pytest.mark.parametrize("chunk,retryable", _ERRORS.values(), ids=_ERRORS.keys())
async def test_an_error_chunk_before_any_text_raises_an_llm_error(chat_settings, chunk, retryable):
    llm = ScriptedOpenAI(chat_settings, [RawStream([chunk])], model="gpt-4o")
    events, error = await drain_stream(llm.provider)

    assert llm.paths == ["/v1/chat/completions"]  # precondition: Chat Completions, not Responses
    assert events == []
    assert error is not None
    assert "openai stream error" in str(error) and "boom" in str(error)
    assert error.retryable is retryable


async def test_an_error_chunk_after_text_raises_after_the_text_it_already_gave(chat_settings):
    llm = ScriptedOpenAI(chat_settings, [RawStream([chat_text_chunk("Hel"), chat_error_chunk("server_error")])])
    events, error = await drain_stream(llm.provider)

    assert [e.text for e in events] == ["Hel"]  # precondition: the text reached the caller first
    assert error is not None and error.retryable


async def test_a_rate_limit_chunk_is_retried_like_a_429(chat_settings):
    """Before the first text, a rate-limit chunk is retried as an HTTP 429 is; the next attempt answers."""
    llm = ScriptedOpenAI(chat_settings, [RawStream([chat_error_chunk("rate_limit_exceeded")]), "Hi"])
    with patch(OPENAI_SLEEP, new_callable=AsyncMock) as sleep:
        events, error = await drain_stream(llm.provider)

    assert error is None
    assert events[-1].response is not None and events[-1].response.content == "Hi"
    assert len(llm.requests) == 2
    sleep.assert_awaited_once()


async def test_a_rate_limit_chunk_on_every_attempt_raises_the_rate_limit(chat_settings):
    replies = [RawStream([chat_error_chunk(None, "429")]) for _ in range(RATE_LIMIT_ATTEMPTS)]
    llm = ScriptedOpenAI(chat_settings, replies)
    with patch(OPENAI_SLEEP, new_callable=AsyncMock), pytest.raises(LLMRateLimitError):
        [e async for e in llm.provider.stream_turn(_HI)]

    assert len(llm.requests) == RATE_LIMIT_ATTEMPTS


async def test_a_rate_limit_chunk_after_text_raises_the_rate_limit_at_once(chat_settings):
    """Once text has been yielded nothing is retried: the caller already has it."""
    llm = ScriptedOpenAI(chat_settings, [RawStream([chat_text_chunk("Hel"), chat_error_chunk("rate_limit_exceeded")])])
    seen: list[str] = []
    with patch(OPENAI_SLEEP, new_callable=AsyncMock) as sleep, pytest.raises(LLMRateLimitError):
        async for event in llm.provider.stream_turn(_HI):
            seen.append(event.text)

    assert seen == ["Hel"]  # precondition: the text reached the caller first
    assert len(llm.requests) == 1
    sleep.assert_not_awaited()
