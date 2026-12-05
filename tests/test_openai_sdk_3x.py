"""The OpenAI SDK's 3.x line (slice 4 of the SDK upgrade): its HTTP layer and the behaviours it changed."""

from __future__ import annotations

import httpx
import httpx2
import openai
import pytest
from openai import AsyncOpenAI
from openai_wire import HI, ScriptedOpenAI, message_item, openai_endpoint_settings, usage

from pincer.llm.openai_common import OpenAICompatibleProvider
from pincer.tools.builtin.transcribe import transcribe_voice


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
        openai,
        "AsyncOpenAI",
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
