"""The OpenAI SDK's 3.x line (slice 4 of the SDK upgrade): its HTTP layer and the behaviours it changed."""

from __future__ import annotations

import json

import httpx
import httpx2
import openai
import pytest
from openai import AsyncOpenAI
from openai_wire import (
    HI,
    ScriptedOpenAI,
    chat_completions_settings,
    drain_stream,
    message_item,
    openai_endpoint_settings,
    serve_openai,
    usage,
)

from pincer.core.agent import _is_context_length_error
from pincer.exceptions import LLMError
from pincer.llm.openai_common import OpenAICompatibleProvider
from pincer.tools.builtin.transcribe import transcribe_voice

# What OpenAI's own wording of a too-long history says (the agent reads the numbers out of it)
_WINDOW = (
    "maximum context length is 4096 tokens. However, you requested 5000 tokens "
    "(1000 in the messages, 4000 in the completion)"
)


async def test_the_openai_provider_sends_through_a_native_httpx2_client(settings):
    """The SDK still accepts a legacy `httpx` client at runtime (when `httpx` is imported), so the suite
    cannot tell a fake that never moved: this pins what the provider itself builds."""
    provider = OpenAICompatibleProvider(openai_endpoint_settings(settings, "gpt-5.2"), "openai")
    try:
        assert isinstance(provider._client._client, httpx2.AsyncClient)
    finally:
        await provider.close()


async def test_a_legacy_httpx_client_for_openai_is_refused_in_tests():
    """The SDK takes a legacy client at runtime, so a fake left on `httpx` would pass for the wrong reason:
    the suite's conftest refuses it, as the SDK's own types do."""
    with pytest.raises(TypeError, match="httpx2"):
        AsyncOpenAI(api_key="sk-test", http_client=httpx.AsyncClient())
    AsyncOpenAI(api_key="sk-test", http_client=httpx2.AsyncClient())  # precondition: the native client is fine


async def test_a_voice_note_is_transcribed_through_the_sdk_on_the_wire(monkeypatch):
    """Transcription has no seam for a transport, so the SDK class is swapped for one that adds a mock
    transport: the request the 3.x SDK really builds (multipart file, model, bearer) and its parsed reply."""
    for name in ("OPENAI_BASE_URL", "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "OPENAI_CUSTOM_HEADERS"):
        monkeypatch.delenv(name, raising=False)
    sent: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200, json={"text": "  hello there  "})

    sdk_client = openai.AsyncOpenAI
    monkeypatch.setattr(
        "pincer.llm.openai_common.AsyncOpenAI",
        lambda **kwargs: sdk_client(**kwargs, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle))),
    )

    text = await transcribe_voice(b"OGG-AUDIO-BYTES", "audio/ogg", "sk-test")

    assert text == "hello there"
    [request] = sent
    assert request.url.path == "/v1/audio/transcriptions"
    assert request.headers["authorization"] == "Bearer sk-test"
    assert b'name="model"\r\n\r\nwhisper-1' in request.content
    assert b'filename="voice.ogg"' in request.content
    assert b"OGG-AUDIO-BYTES" in request.content


async def test_a_cache_write_split_by_lifetime_is_stored_whole_as_a_5_minute_write(settings):
    """The 3.x SDK types `cache_write_tokens_details` (30-minute and 12-hour writes). Pincer prices every
    OpenAI cache write at the 5-minute rate: this pins that gap so changing it is deliberate."""
    body = usage(input_tokens=100, output_tokens=20, cached=10, written=30)
    body["input_tokens_details"]["cache_write_tokens_details"] = {"ttl_30m_tokens": 10, "ttl_12h_tokens": 20}
    llm = ScriptedOpenAI(openai_endpoint_settings(settings, "gpt-6"), [([message_item("ok")], body)], model="gpt-6")

    result = await llm.provider.complete(HI)

    assert (result.cache_write_5m_tokens, result.cache_write_1h_tokens) == (30, 0)
    assert (result.cache_read_tokens, result.input_tokens, result.output_tokens) == (10, 60, 20)


# ── A gateway error keeps its reason ─────────────────────────────────────────

# status, content type, body, what the LLMError text must carry, whether it is a context-length error
_GATEWAY_ERRORS = [
    pytest.param(
        400,
        "application/json",
        {"error": {"message": "Request too large", "type": "invalid_request_error", "code": "context_length_exceeded"}},
        "context_length_exceeded",
        True,
        id="code-only",
    ),
    pytest.param(422, "application/json", {"detail": _WINDOW}, _WINDOW, True, id="detail"),
    pytest.param(
        400,
        "application/json",
        {"error": "prompt is too long: 9000 tokens > 4096 maximum"},
        "prompt is too long",
        True,
        id="error-string",
    ),
    pytest.param(
        502,
        "text/plain",
        "upstream connect error or disconnect/reset",
        "upstream connect error",
        False,
        id="plain-text",
    ),
    pytest.param(
        400,
        "application/json",
        {
            "error": {
                "code": "content_filter",
                "message": "filtered",
                "innererror": {"code": "ResponsibleAIPolicyViolation"},
            }
        },
        "content_filter",
        False,
        id="azure-style",
    ),
]


def _answering(settings, status: int, content_type: str, body: object, *, responses: bool) -> OpenAICompatibleProvider:
    """The OpenAI provider on a mock transport that answers every request with this error, no SDK retries."""
    content = body if isinstance(body, str) else json.dumps(body)
    handler = lambda request: httpx2.Response(status, headers={"content-type": content_type}, content=content.encode())  # noqa: E731
    pinned = openai_endpoint_settings(settings, "gpt-5.2") if responses else chat_completions_settings(settings)
    provider = OpenAICompatibleProvider(pinned, "openai")
    serve_openai(provider, handler, max_retries=0)
    return provider


async def _failure(provider: OpenAICompatibleProvider, how: str) -> LLMError:
    if how == "stream":
        _, error = await drain_stream(provider)
        assert error is not None, "the stream did not fail"  # precondition
        return error
    with pytest.raises(LLMError) as raised:
        await provider.complete(HI)
    return raised.value


@pytest.mark.parametrize("how", ["responses", "chat", "stream"])
@pytest.mark.parametrize(("status", "content_type", "body", "carried", "is_context"), _GATEWAY_ERRORS)
async def test_a_gateway_error_keeps_its_reason_in_the_error_text(
    settings, how, status, content_type, body, carried, is_context
):
    """The 3.x SDK's error message holds only the server's `error.message` (a bare `Error code: 422` for a
    `detail`, a string `error` or a plain-text body), and the agent recognises a too-long history from this text."""
    provider = _answering(settings, status, content_type, body, responses=how == "responses")

    error = await _failure(provider, "stream" if how == "stream" else "complete")

    assert isinstance(error.__cause__, openai.APIStatusError)  # precondition: an HTTP error reached the provider
    assert carried in str(error)
    assert _is_context_length_error(error) is is_context


async def test_a_failed_compaction_names_the_gateways_reason(settings):
    provider = _answering(
        settings, 404, "application/json", {"detail": "no such route /responses/compact"}, responses=True
    )

    with pytest.raises(LLMError) as raised:
        await provider.compact(HI)

    assert isinstance(raised.value.__cause__, openai.APIStatusError)  # precondition: the HTTP error got through
    assert "no such route" in str(raised.value)


async def test_an_error_that_names_its_reason_is_not_repeated(settings):
    body = {"error": {"message": "This model is overloaded", "type": "server_error", "code": "overloaded"}}
    provider = _answering(settings, 500, "application/json", body, responses=True)

    error = await _failure(provider, "complete")

    assert str(error) == "openai API error: 500 Error code: 500 - This model is overloaded"


# ── One credential ───────────────────────────────────────────────────────────


@pytest.fixture
def decoy_env(monkeypatch):
    """Ambient OpenAI variables the 3.x SDK reads: a header block (its Authorization replaced an explicit key),
    an API key and an admin key."""
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "Authorization: Bearer sk-decoy-custom\nX-Decoy: yes")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-decoy-env")
    monkeypatch.setenv("OPENAI_ADMIN_KEY", "sk-decoy-admin")


def _recording(monkeypatch) -> list[httpx2.Request]:
    """Every OpenAI client built from now on (by the provider or by transcription) is the SDK's own class on a
    mock transport that records the requests."""
    sent: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        if request.url.path.endswith("/audio/transcriptions"):
            return httpx2.Response(200, json={"text": "hi"})
        return httpx2.Response(
            200,
            json={
                "id": "c",
                "object": "chat.completion",
                "created": 0,
                "model": "m",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
            },
        )

    sdk_client = openai.AsyncOpenAI

    def build(**kwargs):
        return sdk_client(**kwargs, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)))

    monkeypatch.setattr(openai, "AsyncOpenAI", build)
    monkeypatch.setattr("pincer.llm.openai_common.AsyncOpenAI", build)
    return sent


def _only_credential(request: httpx2.Request) -> str:
    assert len(request.headers.get_list("authorization")) == 1
    assert "x-api-key" not in request.headers
    return request.headers["authorization"]


async def test_the_configured_key_is_the_only_credential_whatever_the_environment_holds(
    settings, decoy_env, monkeypatch
):
    sent = _recording(monkeypatch)
    provider = OpenAICompatibleProvider(chat_completions_settings(settings), "openai")  # key: sk-test

    await provider.complete(HI)
    await provider._client.with_options(max_retries=0).chat.completions.create(model="m", messages=[])

    assert len(sent) == 2  # precondition: both requests went out
    assert [_only_credential(request) for request in sent] == ["Bearer sk-test", "Bearer sk-test"]
    await provider.close()


async def test_a_keyless_compatible_endpoint_sends_the_placeholder_not_an_ambient_credential(
    settings, decoy_env, monkeypatch
):
    sent = _recording(monkeypatch)
    pinned = settings.model_copy(
        update={
            "openai_compatible_provider": "local",
            "openai_compatible_base_url": "http://127.0.0.1:8000/v1",
            "openai_compatible_model": "llama-3.3-70b",
            "responses_api_providers": [],
        }
    )
    provider = OpenAICompatibleProvider(pinned, "local")

    await provider.complete(HI)

    [request] = sent
    assert _only_credential(request) == "Bearer none"
    await provider.close()


async def test_transcription_sends_the_configured_key_too(decoy_env, monkeypatch):
    sent = _recording(monkeypatch)

    assert await transcribe_voice(b"OGG", "audio/ogg", "sk-test") == "hi"  # precondition: the request went out

    [request] = sent
    assert _only_credential(request) == "Bearer sk-test"
