"""
Shared helpers and base class for OpenAI-compatible providers.

Helpers: convert_messages_to_openai, convert_tools_to_openai, parse_openai_response.
Base class: OpenAICompatibleProvider — reads all config from Settings directly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import aclosing
from typing import TYPE_CHECKING, Any, NamedTuple

import openai
from openai import AsyncOpenAI

from pincer.core.log_once import LogOncePerKey
from pincer.exceptions import LLMError, LLMRateLimitError
from pincer.llm.base import (
    STOP_REASON_COMPACTION,
    STOP_REASON_MAX_TOKENS,
    LLMMessage,
    LLMResponse,
    MessageRole,
    SDKClientProvider,
    StreamTurnEvent,
    TokenCounts,
    ToolCall,
    ToolPlan,
    prompt_cache_key,
    rate_limit_attempts,
    rate_limit_backoff,
    transient_status,
)
from pincer.llm.capabilities import SWITCHES, Feature, endpoint_capabilities, learn_from_error
from pincer.llm.model_params import (
    ReasoningWire,
    openai_is_reasoning_model,
    openai_tools_need_off,
    openai_tools_unusable,
    resolve_and_warn,
)
from pincer.llm.openai_responses import (
    convert_messages_to_responses,
    convert_tools_to_responses,
    is_compaction_item,
    parse_responses_response,
)
from pincer.llm.replay import wire_tag

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

    from openai.types.chat import ChatCompletion
    from openai.types.responses import Response

    from pincer.config import Settings
    from pincer.config.llm import ReasoningEffort, ThinkingMode

logger = logging.getLogger(__name__)

# A request refused because its model cannot use tools on the Chat Completions an endpoint fell back to
_FALLBACK_REFUSED = LogOncePerKey(logger, logging.WARNING)


# ── Helpers ───────────────────────────────────────────────────────────────────


# OpenAI rejects requests with more than 128 tools (error 400,
# array_above_max_length) — Anthropic has no such cap, so callers sized for
# the full registry must be truncated here rather than fail every request.
OPENAI_MAX_TOOLS = 128
# OpenAI's finish_reason when the output hit the token limit
_FINISH_REASON_LENGTH = "length"
# Asks a Responses request to return its reasoning items encrypted, so they can be sent back (store=false)
_INCLUDE_ENCRYPTED_REASONING = "reasoning.encrypted_content"
# Stream events that end a Responses reply with its whole `response` (a failed one raises instead)
_ENDING_EVENTS = ("response.completed", "response.incomplete")
# Error kinds of a failure inside a stream (an HTTP 200 whose events or chunks then say it failed), compared
# by `_error_kind` (lowercase, no `_`/`-`), so OpenAI's snake_case and Azure's PascalCase match alike.
# OpenAI-compatible proxies also pass on Anthropic's types (`rate_limit_error`, `api_error`, `overloaded_error`).
# A rate limit (so is the code "429")
_RATE_LIMIT_KINDS = {"ratelimitexceeded", "ratelimiterror", "toomanyrequests"}
# A server error, an unavailable or an overloaded service: worth asking again
_SERVER_ERROR_KINDS = {
    "servererror",
    "internalservererror",
    "apierror",
    "serviceunavailable",
    "serviceunavailableerror",
    "overloaded",
    "overloadederror",
}
# An error code that is an HTTP status; a longer number is a provider's own code (4290, 1305) and says nothing here
_HTTP_STATUS_CODE = re.compile(r"[1-5][0-9]{2}")
# The first wait after a 429, which the SDK's error carries no retry-after for here; it doubles per retry
_RATE_LIMIT_WAIT_S = 5.0
# How much of an error body goes into an error's text (a gateway can answer with a whole HTML page)
_ERROR_BODY_CHARS = 500


def build_openai_client(api_key: str, *, base_url: str | None = None, max_retries: int = 2) -> AsyncOpenAI:
    """The one way Pincer builds an OpenAI client: the configured key is the only credential.

    The 3.x SDK reads `OPENAI_CUSTOM_HEADERS` from the environment, and an `Authorization` in it replaces the key
    passed here (2.x ignored the variable). Passing the header explicitly makes the SDK drop the ambient one.
    """
    return AsyncOpenAI(
        api_key=api_key,
        base_url=base_url,
        max_retries=max_retries,
        default_headers={"Authorization": f"Bearer {api_key}"},
    )


def cap_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The first ``OPENAI_MAX_TOOLS`` tools; the rest are named in a warning."""
    if len(tools) > OPENAI_MAX_TOOLS:
        logger.warning(
            "%d tools exceed OpenAI's %d-tool limit — sending the first %d and dropping: %s",
            len(tools),
            OPENAI_MAX_TOOLS,
            OPENAI_MAX_TOOLS,
            ", ".join(t.get("name", "?") for t in tools[OPENAI_MAX_TOOLS:]),
        )
        tools = tools[:OPENAI_MAX_TOOLS]
    return tools


def convert_tools_to_openai(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Anthropic-style tool defs to OpenAI function-calling format."""
    tools = cap_tools(tools)
    oai_tools: list[dict[str, Any]] = []
    for tool in tools:
        oai_tools.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {}),
                },
            }
        )
    return oai_tools


def convert_messages_to_openai(
    messages: list[LLMMessage],
    system: str | None = None,
) -> list[dict[str, Any]]:
    """Convert unified LLMMessage list to OpenAI API format."""
    result: list[dict[str, Any]] = []
    if system:
        result.append({"role": "system", "content": system})

    for msg in messages:
        if msg.role == MessageRole.SYSTEM:
            result.append({"role": "system", "content": msg.content})
        elif msg.role == MessageRole.TOOL_RESULT:
            result.append(
                {
                    "role": "tool",
                    "tool_call_id": msg.tool_call_id or "",
                    "content": msg.content,
                }
            )
        elif msg.role == MessageRole.ASSISTANT and msg.tool_calls:
            tool_calls_api = []
            for tc in msg.tool_calls:
                tool_calls_api.append(
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments),
                        },
                    }
                )
            result.append(
                {
                    "role": "assistant",
                    "content": msg.content or None,
                    "tool_calls": tool_calls_api,
                }
            )
        elif msg.images or msg.context:
            # Pincer's context block first, then the images, then the user's words
            content_parts: list[dict[str, Any]] = []
            if msg.context:
                content_parts.append({"type": "text", "text": msg.context})
            for img in msg.images:
                content_parts.append(
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:{img.media_type};base64,{img.data}",
                        },
                    }
                )
            if msg.content:
                content_parts.append({"type": "text", "text": msg.content})
            result.append({"role": msg.role.value, "content": content_parts})
        else:
            result.append({"role": msg.role.value, "content": msg.content})

    return result


def _normalize_finish_reason(finish_reason: str | None) -> str:
    """Report OpenAI's ``length`` as ``max_tokens``, like Anthropic, so one
    truncation check covers both wires; other reasons pass through."""
    if finish_reason == _FINISH_REASON_LENGTH:
        return STOP_REASON_MAX_TOKENS
    return finish_reason or ""


def _token_count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _usage_counts(usage: Any) -> TokenCounts:
    """The token counts of an OpenAI `usage` (None when the API sent none).

    `prompt_tokens` is the whole prompt: the cached part (`cached_tokens`) and, where the
    API reports it (Azure, gpt-6), the part written to the cache (`cache_write_tokens`,
    stored as 5-minute writes) come out of it, leaving uncached input.
    """
    prompt = _token_count(getattr(usage, "prompt_tokens", 0))
    details = getattr(usage, "prompt_tokens_details", None)
    read = _token_count(getattr(details, "cached_tokens", 0))
    # Typed in the 3.x SDK (an int), absent from a response of an endpoint that does not report it
    written = _token_count(getattr(details, "cache_write_tokens", 0))
    return TokenCounts(
        input_tokens=max(0, prompt - read - written),
        cache_write_5m_tokens=written,
        cache_write_1h_tokens=0,
        cache_read_tokens=read,
        output_tokens=_token_count(getattr(usage, "completion_tokens", 0)),
    )


def _responses_usage_counts(usage: Any) -> TokenCounts:
    """The token counts of a Responses `usage` (None when the API sent none).

    `input_tokens` is the whole prompt: the cached part (`cached_tokens`, billed reads) and the part
    written to the cache (`cache_write_tokens`, stored as 5-minute writes) come out of it. `output_tokens`
    includes the reasoning tokens, which are billed as output.
    """
    total = _token_count(getattr(usage, "input_tokens", 0))
    details = getattr(usage, "input_tokens_details", None)
    read = _token_count(getattr(details, "cached_tokens", 0))
    # Typed in the 3.x SDK (an int), absent from a response of an endpoint that does not report it
    written = _token_count(getattr(details, "cache_write_tokens", 0))
    return TokenCounts(
        input_tokens=max(0, total - read - written),
        cache_write_5m_tokens=written,
        cache_write_1h_tokens=0,
        cache_read_tokens=read,
        output_tokens=_token_count(getattr(usage, "output_tokens", 0)),
    )


def parse_openai_response(response: ChatCompletion) -> LLMResponse:
    """Parse OpenAI ChatCompletion into unified LLMResponse."""
    choice = response.choices[0]
    message = choice.message
    tool_calls: list[ToolCall] = []

    if message.tool_calls:
        for tc in message.tool_calls:
            if tc.type != "function":  # skip non-function (custom) tool calls
                continue
            try:
                args = json.loads(tc.function.arguments)
            except json.JSONDecodeError:
                args = {}
            tool_calls.append(ToolCall(id=tc.id, name=tc.function.name, arguments=args))

    return LLMResponse(
        content=message.content or "",
        tool_calls=tool_calls,
        model=response.model,
        stop_reason=_normalize_finish_reason(choice.finish_reason),
        **_usage_counts(response.usage),
    )


class _StreamFailed(Exception):
    """A Responses stream that failed after it started: the `error` event or a `response.failed` event."""

    def __init__(self, code: str | None, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.type = None
        self.message = message


class _StreamFailure(NamedTuple):
    """How a failed streamed request is handled."""

    rate_limited: bool  # waited out and asked again (`_wait_after_rate_limit`)
    retryable: bool  # worth asking again: the router gives the primary its last try
    detail: str  # what the error says


def _error_text(error: openai.APIStatusError) -> str:
    """What an HTTP error says. The SDK's own message holds only the server's `error.message` (since 3.38), and
    a bare `Error code: 422` when the body has none (`{"detail": ...}`, a string `error`, plain text, HTML), so
    the body is added then, and the body's `code` when the message lacks it: the agent recognises a history
    that is too long (`context_length_exceeded`) from this text."""
    text = error.message
    body = error.body
    if text.strip() == f"Error code: {error.status_code}" and body not in (None, "", {}, []):
        shown = body if isinstance(body, str) else json.dumps(body, default=str)
        text += f" - {shown[:_ERROR_BODY_CHARS]}"
    code = body.get("code") if isinstance(body, dict) else None
    if code is not None and str(code) not in text:
        text += f" (code: {code})"
    return text


def _stream_failure(error: openai.APIError | _StreamFailed) -> _StreamFailure:
    """How to handle a failed stream request: an HTTP error, a Responses failure event, or the SDK's
    error for an error payload inside a stream (Azure's Responses shape, a Chat Completions error chunk)."""
    if isinstance(error, openai.APIStatusError):
        detail = f"{error.status_code} {_error_text(error)}"
        return _StreamFailure(error.status_code == 429, transient_status(error.status_code), detail)
    kinds = {_error_kind(kind) for kind in (error.code, error.type) if isinstance(kind, str | int)}
    statuses = {int(kind) for kind in kinds if _HTTP_STATUS_CODE.fullmatch(kind)}
    rate_limited = bool(kinds & _RATE_LIMIT_KINDS) or 429 in statuses
    retryable = bool(kinds & _SERVER_ERROR_KINDS) or any(transient_status(s) for s in statuses - {429})
    return _StreamFailure(rate_limited, retryable, error.message)


def _error_kind(kind: str | int) -> str:
    """An error code or type as `_RATE_LIMIT_KINDS` and `_SERVER_ERROR_KINDS` hold it."""
    return str(kind).lower().replace("_", "").replace("-", "")


# ── Base class ────────────────────────────────────────────────────────────────


class OpenAICompatibleProvider(SDKClientProvider[AsyncOpenAI]):
    """Provider for any OpenAI-wire endpoint.

    `provider == "openai"` uses the well-known API (key + built-in base URL); any
    other name uses the configured compatible endpoint (base URL + optional key).
    The model id is passed straight through — no claude→model mapping.
    """

    def __init__(self, settings: Settings, provider: str) -> None:
        self._provider_name = provider

        if provider == "openai":
            api_key = settings.openai_api_key.get_secret_value()
            if not api_key:
                raise ValueError("provider 'openai' needs PINCER_OPENAI_API_KEY")
            base_url = settings.openai_base_url
            model = settings.openai_model or settings.default_model
        else:
            api_key = settings.openai_compatible_api_key.get_secret_value() or "none"
            base_url = settings.openai_compatible_base_url
            model = settings.openai_compatible_model or settings.default_model

        # An OpenAI-wire endpoint won't accept an Anthropic-native model id. This
        # catches PINCER_DEFAULT_MODEL (a claude-* default) leaking onto an OpenAI
        # provider with no model of its own — fail fast instead of a runtime 404.
        if model.startswith("claude"):
            env = "PINCER_OPENAI_MODEL" if provider == "openai" else "PINCER_OPENAI_COMPATIBLE_MODEL"
            raise ValueError(
                f"OpenAI-wire provider {provider!r} resolved to model {model!r}, which an OpenAI "
                f"endpoint will reject. Set {env} to a model this endpoint supports."
            )

        from pincer.llm.router import is_free_provider  # the router imports this module

        # Strict endpoints reject the unknown field (a 400 on every request), and a keyless local
        # endpoint has no paid cache to key: only the providers listed as accepting it get a key
        self._sends_cache_key = provider in settings.prompt_cache_key_providers and not is_free_provider(
            settings, provider
        )
        self._set_client(build_openai_client(api_key, base_url=base_url))
        # Chat Completions (today's code) or the Responses API for this endpoint, read once
        self._settings = settings
        self._default_model = model
        self._default_max_tokens = settings.max_tokens
        self._default_temperature = settings.temperature
        # Read once: every request of a turn sends the same effort/thinking
        self._reasoning_effort = settings.reasoning_effort
        self._thinking = settings.thinking

    @property
    def _responses_api(self) -> bool:
        """Whether this endpoint is called on the Responses API now: listed, and not switched off by an
        error (read at every call, so a switch takes effect at once)."""
        return endpoint_capabilities(self._settings, self._provider_name).responses_api

    # OpenAI reasoning models reject `max_tokens` (want `max_completion_tokens`)
    # and any non-default temperature.
    def _normalize_kwargs(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        model = str(kwargs.get("model", ""))
        if openai_is_reasoning_model(model):
            kwargs["max_completion_tokens"] = kwargs.pop("max_tokens")
            kwargs.pop("temperature", None)
            logger.debug("Dropping temperature: %s does not accept it", model)
        return kwargs

    def _build_kwargs(
        self,
        messages: list[LLMMessage],
        tools: list[dict[str, Any]] | None,
        model: str | None,
        max_tokens: int | None,
        temperature: float | None,
        system: str | None,
        reasoning_effort: ReasoningEffort | None = None,
        thinking: ThinkingMode | None = None,
        pinned: bool = False,
    ) -> dict[str, Any]:
        """Request kwargs shared by complete / stream / stream_turn."""
        model = model or self._default_model
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens or self._default_max_tokens,
            "temperature": temperature if temperature is not None else self._default_temperature,
            "messages": convert_messages_to_openai(messages, system),
        }
        if tools:
            kwargs["tools"] = convert_tools_to_openai(tools)
        if self._sends_cache_key and (cache_key := prompt_cache_key()):
            # One key per conversation routes its requests to the same cache (issue #357, Q21)
            kwargs["prompt_cache_key"] = cache_key
        # A per-call value (voice, summary) replaces the global setting; None keeps it.
        reasoning = resolve_and_warn(
            ReasoningWire.OPENAI,
            model,
            self._reasoning_effort if reasoning_effort is None else reasoning_effort,
            self._thinking if thinking is None else thinking,
            pinned=pinned,
            with_tools=bool(tools),
        )
        kwargs.update(reasoning.fragment)
        return self._normalize_kwargs(kwargs)

    def _build_responses_kwargs(
        self,
        messages: list[LLMMessage],
        tools: list[dict[str, Any]] | None,
        model: str | None,
        max_tokens: int | None,
        temperature: float | None,
        system: str | None,
        reasoning_effort: ReasoningEffort | None = None,
        thinking: ThinkingMode | None = None,
        pinned: bool = False,
    ) -> dict[str, Any]:
        """Request kwargs of a Responses call: stateless (`store` false), reasoning items encrypted."""
        model = model or self._default_model
        kwargs: dict[str, Any] = {
            "model": model,
            "input": convert_messages_to_responses(messages, wire_tag(self._provider_name, model)),
            "store": False,
            "max_output_tokens": max_tokens or self._default_max_tokens,
        }
        if system:
            kwargs["instructions"] = system
        if tools:
            kwargs["tools"] = convert_tools_to_responses(cap_tools(tools))
        if openai_is_reasoning_model(model):
            kwargs["include"] = [_INCLUDE_ENCRYPTED_REASONING]
        else:  # a reasoning model rejects a temperature
            kwargs["temperature"] = temperature if temperature is not None else self._default_temperature
        if self._sends_cache_key and (cache_key := prompt_cache_key()):
            kwargs["prompt_cache_key"] = cache_key
        # The same effort rules as Chat Completions; the Responses API takes the level as `reasoning.effort`
        reasoning = resolve_and_warn(
            ReasoningWire.OPENAI_RESPONSES,
            model,
            self._reasoning_effort if reasoning_effort is None else reasoning_effort,
            self._thinking if thinking is None else thinking,
            pinned=pinned,
            with_tools=bool(tools),
        )
        if effort := reasoning.fragment.get("reasoning_effort"):
            kwargs["reasoning"] = {"effort": effort}
        return kwargs

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        system: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        thinking: ThinkingMode | None = None,
        pinned: bool = False,
        tool_plan: ToolPlan | None = None,  # this wire sends `tools`, the conversation's list
    ) -> LLMResponse:
        for attempt in range(2):
            caps = endpoint_capabilities(self._settings, self._provider_name)
            responses = caps.responses_api
            build = self._build_responses_kwargs if responses else self._build_kwargs
            effort, think = reasoning_effort, thinking
            if not responses:
                effort, think = self._chat_fallback_reasoning(model, tools, effort, think)
            kwargs = build(
                messages,
                tools,
                model,
                max_tokens,
                temperature,
                system,
                reasoning_effort=effort,
                thinking=think,
                pinned=pinned,
            )
            try:
                response = await self._call_with_retry(kwargs, responses=responses)
            except openai.APIStatusError as e:
                if attempt == 0 and responses and learn_from_error(self._settings, self._provider_name, e, caps):
                    continue  # the endpoint has no /responses: the same request goes to Chat Completions
                message = f"{self._provider_name} API error: {e.status_code} {_error_text(e)}"
                wire = wire_tag(self._provider_name, kwargs["model"])
                raise LLMError(message, retryable=transient_status(e.status_code), wire=wire) from e
            except openai.APIConnectionError as e:
                raise LLMError(f"{self._provider_name} connection error: {e}") from e
            break

        result = self._parse_responses(response, kwargs["model"]) if responses else parse_openai_response(response)
        result.provider = self._provider_name
        result.request_model = kwargs["model"]
        return result

    def _chat_fallback_reasoning(
        self,
        model: str | None,
        tools: list[dict[str, Any]] | None,
        effort: ReasoningEffort | None,
        thinking: ThinkingMode | None,
    ) -> tuple[ReasoningEffort | None, ThinkingMode | None]:
        """The reasoning settings of a Chat Completions request that fell back from the Responses API (D11).

        Chat Completions takes a gpt-6 model's tools only with reasoning off: a model that has no off level
        (astra, 6.1-sol) cannot be used with tools there, so the request fails with a clear error and sends
        nothing; the others get no effort and no thinking setting, which sends `none`, whatever the
        operator set for the Responses API. Anything else is unchanged.
        """
        name = model or self._default_model
        if (
            not tools
            or self._provider_name not in self._settings.responses_api_providers
            or not (SWITCHES.is_off(self._provider_name, Feature.RESPONSES_API))
        ):
            return effort, thinking
        if openai_tools_unusable(name):
            message = (
                f"{self._provider_name}: {name} needs the Responses API to use tools, and this endpoint has no "
                f"/responses (HTTP {self._switch_status()})"
            )
            _FALLBACK_REFUSED.log(
                f"{self._provider_name}|{name}",
                "Endpoint %s has no /responses (HTTP %d) and %s cannot use tools on Chat Completions: its "
                "requests with tools fail until restart",
                self._provider_name,
                self._switch_status(),
                name,
            )
            raise LLMError(message)
        if openai_tools_need_off(name):
            return "", ""
        return effort, thinking

    def _switch_status(self) -> int:
        return next(
            (
                s.status
                for s in SWITCHES.listed()
                if s.endpoint == self._provider_name and s.feature is Feature.RESPONSES_API
            ),
            0,
        )

    async def compact(self, messages: list[LLMMessage], *, model: str | None = None) -> LLMResponse:
        """Ask the server to compact `messages` (`/responses/compact`), the input a turn sent.

        The body is the model and the input items and nothing else: the preserved-reasoning guide says to
        omit `instructions`, and the endpoint takes no tools. The returned window (the user messages it
        keeps and the encrypted compaction item) comes back as `raw`, tagged with the wire, to be stored
        and sent as it is; `stop_reason == "compaction"` says it holds a compaction item.
        """
        model = model or self._default_model
        wire = wire_tag(self._provider_name, model)
        kwargs: dict[str, Any] = {"model": model, "input": convert_messages_to_responses(messages, wire)}
        caps = endpoint_capabilities(self._settings, self._provider_name)
        try:
            response = await self._request_client().responses.compact(**kwargs)
        except openai.APIStatusError as e:
            # A 404 here switches the endpoint's compaction off (the Compactor then uses the summary model)
            learn_from_error(self._settings, self._provider_name, e, caps)
            message = f"{self._provider_name} API error: {e.status_code} {_error_text(e)}"
            raise LLMError(message, retryable=transient_status(e.status_code)) from e
        except openai.APIConnectionError as e:
            raise LLMError(f"{self._provider_name} connection error: {e}") from e

        # The SDK types the retained user messages as output messages (`input_text` parts) and warns on dump
        window = [item.model_dump(mode="json", exclude_none=True, warnings=False) for item in response.output]
        counts = _responses_usage_counts(response.usage)
        has_item = any(is_compaction_item(item) for item in window)
        return LLMResponse(
            model=model,
            provider=self._provider_name,
            request_model=model,
            stop_reason=STOP_REASON_COMPACTION if has_item else "stop",
            raw=window,
            wire=wire,
            input_tokens=counts["input_tokens"],
            cache_write_5m_tokens=counts["cache_write_5m_tokens"],
            cache_read_tokens=counts["cache_read_tokens"],
            output_tokens=counts["output_tokens"],
        )

    def _parse_responses(self, response: Response, model: str) -> LLMResponse:
        """A Responses reply as a unified response, with its usage and a log line about its reasoning."""
        result = parse_responses_response(response, wire_tag(self._provider_name, model))
        counts = _responses_usage_counts(response.usage)
        result.input_tokens = counts["input_tokens"]
        result.cache_write_5m_tokens = counts["cache_write_5m_tokens"]
        result.cache_read_tokens = counts["cache_read_tokens"]
        result.output_tokens = counts["output_tokens"]
        self._log_reasoning(response, model)
        return result

    def _log_reasoning(self, response: Response, model: str) -> None:
        """How much of the output was reasoning, and which reasoning mode the API says it used
        (`current_turn`: earlier turns' reasoning is not rendered). Counts and a mode name only."""
        details = getattr(response.usage, "output_tokens_details", None)
        reasoning = getattr(response.reasoning, "context", None) if response.reasoning else None
        logger.debug(
            "%s %s: %d output tokens, of which %d reasoning; reasoning context %s",
            self._provider_name,
            model,
            _token_count(getattr(response.usage, "output_tokens", 0)),
            _token_count(getattr(details, "reasoning_tokens", 0)),
            reasoning or "unreported",
        )

    async def stream_turn(
        self,
        messages: list[LLMMessage],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
        system: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        thinking: ThinkingMode | None = None,
        tool_plan: ToolPlan | None = None,  # this wire sends `tools`, the conversation's list
    ) -> AsyncIterator[StreamTurnEvent]:
        """True single-generation streaming (Sprint 5): content deltas are
        yielded as they arrive; tool-call deltas are assembled across chunks
        and returned with usage in the final event — same contract as the
        Anthropic implementation, so the voice pipeline can run either.

        A 429 before the first event is retried as `complete()` retries it; once
        text has been yielded nothing is retried, since the caller already has it.
        An error chunk inside the stream raises an `LLMError` like an HTTP error does,
        retryable when its error code or type is transient (`_stream_failure`).
        A listed endpoint streams on the Responses API (``_stream_responses``) and gives the
        caller the same events."""
        caps = endpoint_capabilities(self._settings, self._provider_name)
        if caps.responses_api:
            kwargs = self._build_responses_kwargs(
                messages,
                tools,
                model,
                max_tokens,
                temperature,
                system,
                reasoning_effort=reasoning_effort,
                thinking=thinking,
            )
            kwargs["stream"] = True
            started = False
            try:
                # aclosing: a caller that stops reading closes the request's stream too, at once
                async with aclosing(self._stream_responses(kwargs)) as events:
                    async for event in events:
                        started = True
                        yield event
                return
            except LLMError as e:
                # An endpoint without /responses answers before any event: the same turn streams on Chat Completions
                cause = e.__cause__
                if started or not isinstance(cause, openai.APIStatusError):
                    raise
                if not learn_from_error(self._settings, self._provider_name, cause, caps):
                    raise
            async for event in self.stream_turn(
                messages, tools, model, max_tokens, temperature, system, reasoning_effort, thinking
            ):
                yield event
            return
        reasoning_effort, thinking = self._chat_fallback_reasoning(model, tools, reasoning_effort, thinking)
        kwargs = self._build_kwargs(
            messages,
            tools,
            model,
            max_tokens,
            temperature,
            system,
            reasoning_effort=reasoning_effort,
            thinking=thinking,
        )
        kwargs["stream"] = True
        kwargs["stream_options"] = {"include_usage": True}

        attempts = rate_limit_attempts()
        for attempt in range(attempts):
            started = False
            text_parts: list[str] = []
            tool_accum: dict[int, dict[str, str]] = {}
            finish_reason = ""
            model_name = ""
            usage: Any = None
            try:
                stream = await self._request_client().chat.completions.create(**kwargs)
                async for chunk in stream:
                    if getattr(chunk, "usage", None):
                        usage = chunk.usage
                    model_name = getattr(chunk, "model", "") or model_name
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    delta = choice.delta
                    if delta and delta.content:
                        text_parts.append(delta.content)
                        started = True
                        yield StreamTurnEvent(text=delta.content)
                    if delta and delta.tool_calls:
                        for tc in delta.tool_calls:
                            slot = tool_accum.setdefault(tc.index, {"id": "", "name": "", "args": ""})
                            if tc.id:
                                slot["id"] = tc.id
                            if tc.function and tc.function.name:
                                slot["name"] += tc.function.name
                            if tc.function and tc.function.arguments:
                                slot["args"] += tc.function.arguments
                    if choice.finish_reason:
                        finish_reason = choice.finish_reason
                break
            except openai.APIConnectionError as e:
                raise LLMError(f"{self._provider_name} connection error: {e}") from e
            except openai.APIError as e:  # an HTTP error, or the SDK's error for an error chunk in the stream
                await self._wait_or_raise(e, kwargs, started=started, attempt=attempt, attempts=attempts)

        tool_calls: list[ToolCall] = []
        for index in sorted(tool_accum):
            slot = tool_accum[index]
            try:
                arguments = json.loads(slot["args"]) if slot["args"] else {}
            except json.JSONDecodeError:
                logger.warning("Unparseable streamed tool arguments for %s — using {}", slot["name"])
                arguments = {}
            tool_calls.append(ToolCall(id=slot["id"] or f"call_{index}", name=slot["name"], arguments=arguments))

        yield StreamTurnEvent(
            response=LLMResponse(
                content="".join(text_parts),
                tool_calls=tool_calls,
                model=model_name,
                provider=self._provider_name,
                request_model=kwargs["model"],
                stop_reason=_normalize_finish_reason(finish_reason),
                **_usage_counts(usage),
            )
        )

    async def _stream_responses(self, kwargs: dict[str, Any]) -> AsyncGenerator[StreamTurnEvent]:
        """One streamed Responses request: the text deltas as they arrive, then the final response.

        The final response is built from the items of the `response.output_item.done` events laid over
        the terminal event's own output: the docs give the complete reasoning item (its
        `encrypted_content` included) only there. The terminal event can be `response.incomplete`
        (the output limit), which the SDK's `get_final_response` would turn into an error.
        """
        attempts = rate_limit_attempts()
        for attempt in range(attempts):
            started = False
            done: dict[int, Any] = {}
            terminal: Response | None = None
            try:
                stream = await self._request_client().responses.create(**kwargs)
                async with stream:  # closes the HTTP stream when the caller stops reading
                    async for event in stream:
                        if event.type == "response.output_text.delta":
                            if event.delta:
                                started = True
                                yield StreamTurnEvent(text=event.delta)
                        elif event.type == "response.output_item.done":
                            done[event.output_index] = event.item
                        elif event.type in _ENDING_EVENTS:
                            terminal = event.response  # type: ignore[union-attr]
                        elif event.type == "response.failed":
                            failure = event.response.error
                            raise _StreamFailed(failure.code if failure else None, failure.message if failure else "")
                        elif event.type == "error":
                            raise _StreamFailed(event.code, event.message)
                break
            except openai.APIConnectionError as e:
                raise LLMError(f"{self._provider_name} connection error: {e}") from e
            except (openai.APIError, _StreamFailed) as e:
                await self._wait_or_raise(e, kwargs, started=started, attempt=attempt, attempts=attempts)

        if terminal is None:
            raise LLMError(f"{self._provider_name} stream ended without a final response", retryable=True)
        items = dict(enumerate(terminal.output))
        items.update(done)
        response = terminal.model_copy(update={"output": [items[index] for index in sorted(items)]})
        result = self._parse_responses(response, kwargs["model"])
        result.provider = self._provider_name
        result.request_model = kwargs["model"]
        yield StreamTurnEvent(response=result)

    async def _wait_or_raise(
        self,
        error: openai.APIError | _StreamFailed,
        kwargs: dict[str, Any],
        *,
        started: bool,
        attempt: int,
        attempts: int,
    ) -> None:
        """After a failed streamed request: a rate limit waits and returns, so the caller's loop makes the
        next attempt (or raises when none is left, see `_wait_after_rate_limit`); anything else raises an
        `LLMError`, retryable when the failure is transient."""
        failure = _stream_failure(error)
        if failure.rate_limited:
            await self._wait_after_rate_limit(error, started=started, attempt=attempt, attempts=attempts)
            return
        wire = wire_tag(self._provider_name, kwargs["model"])
        message = f"{self._provider_name} stream error: {failure.detail}"
        raise LLMError(message, retryable=failure.retryable, wire=wire) from error

    async def _wait_after_rate_limit(self, error: BaseException, *, started: bool, attempt: int, attempts: int) -> None:
        """After a rate limit of a streamed request: wait before the next attempt, or raise when none is
        left or text has already been yielded (the caller has it, so nothing is retried)."""
        if started or attempt == attempts - 1:
            raise LLMRateLimitError(retry_after=_RATE_LIMIT_WAIT_S) from error
        wait = rate_limit_backoff(_RATE_LIMIT_WAIT_S, attempt)
        logger.warning("%s rate limited, retrying in %.1fs", self._provider_name, wait)
        await asyncio.sleep(wait)

    async def _call_with_retry(self, kwargs: dict[str, Any], *, responses: bool = False) -> Any:
        """One request, with the 429 retries; the Responses API when ``responses``, else Chat Completions."""
        attempts = rate_limit_attempts()
        for attempt in range(attempts):
            try:
                client = self._request_client()
                if responses:
                    return await client.responses.create(**kwargs)
                return await client.chat.completions.create(**kwargs)
            except openai.RateLimitError as e:
                if attempt == attempts - 1:
                    raise LLMRateLimitError(retry_after=_RATE_LIMIT_WAIT_S) from e
                wait = rate_limit_backoff(_RATE_LIMIT_WAIT_S, attempt)
                logger.warning("%s rate limited, retrying in %.1fs", self._provider_name, wait)
                await asyncio.sleep(wait)
        raise LLMError("Exhausted retries")
