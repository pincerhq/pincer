"""
Anthropic Claude provider implementation.

Supports: tool use, streaming, vision (images), rate limit retry.
Uses the official anthropic Python SDK with AsyncAnthropic.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import anthropic
from anthropic import AsyncAnthropic, omit

from pincer.exceptions import LLMError, LLMRateLimitError
from pincer.llm.anthropic_http import key_header_client
from pincer.llm.base import (
    LLMMessage,
    LLMResponse,
    MessageRole,
    SDKClientProvider,
    StreamTurnEvent,
    ThinkingDrop,
    TokenCounts,
    ToolCall,
    ToolPlan,
    rate_limit_attempts,
    rate_limit_backoff,
    transient_status,
)
from pincer.llm.capabilities import (
    BINDING_BETA,
    COMPACTION_BETA,
    MAX_TRIES,
    SWITCHES,
    TOOL_CHANGES_BETA,
    Feature,
    anthropic_error_field,
    endpoint_capabilities,
    learn_from_error,
)
from pincer.llm.model_params import (
    ReasoningWire,
    endpoint_takes_temperature,
    resolve_and_warn,
    takes_tool_changes,
    thinking_is_bound,
)
from pincer.llm.replay import replayable_raw, wire_tag

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable

    from anthropic.types import Message, Usage
    from anthropic.types.beta import BetaMessage, BetaUsage
    from anthropic.types.beta.beta_compaction_iteration_usage import BetaCompactionIterationUsage

    from pincer.config import Settings
    from pincer.config.llm import ReasoningEffort, ThinkingMode

logger = logging.getLogger(__name__)

# Content block types that carry a response's thinking
_THINKING_TYPES = frozenset({"thinking", "redacted_thinking"})
# Prompt cache breakpoints. The conversation always uses the top-level automatic marker, which is the API's default
# kind: it lives 5 minutes and carries no `ttl` key (`_AUTOMATIC`). The tools and the system prompt take the
# lifetime of the `prompt_cache_ttl` setting: `5m` (the default) sends the same marker, `1h` is the opt-in longer
# kind (`_ONE_HOUR`), so messages up to an hour apart reuse the prefix at a higher write price
_AUTOMATIC: dict[str, str] = {"type": "ephemeral"}
_ONE_HOUR: dict[str, str] = {"type": "ephemeral", "ttl": "1h"}
_BREAKPOINTS: dict[str, dict[str, str]] = {"5m": _AUTOMATIC, "1h": _ONE_HOUR}
# On-demand compaction (issue #358): the request that asks for a summary carries the beta of
# `COMPACTION_BETA`; `thinking.block_binding` (thinking-block binding controls) is accepted with `BINDING_BETA`
_COMPACTION_PARAMETER = {"compaction": {"type": "summarize"}}
# Error types worth asking again whatever the HTTP status they arrive with (issue #371)
_TRANSIENT_ERROR_TYPES = frozenset({"overloaded_error", "api_error", "rate_limit_error"})
# A converted message's private tag in deferred mode: the tools its source message surfaced. It rides through the
# validator (a dropped message takes it along, a merge unions it) and `_place_additions` turns it into a system
# message after the merged run; it never reaches a request body.
_SURFACED = "_surfaced"


class AnthropicCompatibleProvider(SDKClientProvider[AsyncAnthropic]):
    """Provider for any Anthropic-wire endpoint.

    `provider == "anthropic"` uses the well-known API (key + SDK default
    endpoint); any other name uses the configured compatible endpoint
    (base URL + optional key) — local proxies, gateways, etc.
    """

    def __init__(self, settings: Settings, provider: str) -> None:
        self._settings = settings
        self._provider_name = provider

        if provider == "anthropic":
            api_key = settings.anthropic_api_key.get_secret_value()
            if not api_key:
                raise ValueError("provider 'anthropic' needs PINCER_ANTHROPIC_API_KEY")
            base_url: str | None = None
            model = settings.anthropic_model or settings.default_model
            client_options: dict[str, Any] = {}
        else:
            api_key = settings.anthropic_compatible_api_key.get_secret_value() or "none"
            base_url = settings.anthropic_compatible_base_url
            model = settings.anthropic_compatible_model or settings.default_model
            # Only this endpoint, only when asked: the default client sends the key as a bearer token
            client_options = (
                {"http_client": key_header_client(base_url)} if settings.anthropic_compatible_x_api_key_header else {}
            )

        # One explicit credential (the SDK then reads none from the environment), sent as `Authorization: Bearer`.
        # The 2.x SDK also reads ANTHROPIC_CUSTOM_HEADERS, whose `Authorization` replaces the key and whose
        # `X-Api-Key` goes out beside it: both are pinned here, so the configured key is the only credential sent
        # (the other lines of that variable still are). The SDK's own OpenTelemetry tracing is off: with a tracer
        # provider registered (the `telemetry` extra) it would open a span per call and send `traceparent`
        client_options["default_headers"] = {"Authorization": f"Bearer {api_key}", "X-Api-Key": omit}
        self._set_client(
            AsyncAnthropic(api_key=api_key, base_url=base_url, max_retries=2, open_telemetry=False, **client_options)
        )
        self._default_model = model
        self._default_max_tokens = settings.max_tokens
        self._default_temperature = settings.temperature
        # Read once: every request of a turn sends the same effort/thinking
        # (changing them mid-conversation invalidates the prompt cache).
        self._reasoning_effort = settings.reasoning_effort
        self._thinking = settings.thinking

    def _cached(self, tools: list[dict[str, Any]] | None, system: str | None) -> dict[str, Any]:
        """The ``tools``, ``system`` and ``cache_control`` kwargs, with the cache breakpoints.

        Only a request with tools is cached: it is an agent loop (chat, voice, headless) whose
        prefix is sent again on every request. One-shot calls (summaries, extractions) send no
        tools, and caching their prompt would only pay the write premium for nothing read back.
        Three breakpoints, in TTL order: the last tool and the end of the system prompt for the
        `prompt_cache_ttl` (5 minutes by default), then the conversation through top-level automatic
        caching (5 minutes); a 1-hour breakpoint thus always comes before a 5-minute one, as the API requires.
        Messages are never marked, so stored history is sent unchanged. The API answers 400 to a breakpoint
        on a deferred tool, so it goes on the last tool that is not deferred (the last tool, in list mode,
        where none is); with every tool deferred the tools carry none, and the system prompt's breakpoint
        covers them.
        """
        kwargs: dict[str, Any] = {}
        cache = bool(tools) and getattr(self._settings, "prompt_cache_tools", True)
        marker = _BREAKPOINTS[self._settings.prompt_cache_ttl]
        if tools:
            kwargs["tools"] = tools
            last = next((i for i in reversed(range(len(tools))) if not _deferred(tools[i])), None)
            if cache and last is not None:
                kwargs["tools"] = [
                    {**tool, "cache_control": dict(marker)} if i == last else tool for i, tool in enumerate(tools)
                ]
        if system:
            kwargs["system"] = [{"type": "text", "text": system, "cache_control": dict(marker)}] if cache else system
        if cache:
            kwargs["cache_control"] = dict(_AUTOMATIC)
        return kwargs

    def _build_kwargs(
        self,
        messages: list[LLMMessage],
        tools: list[dict[str, Any]] | None,
        model: str | None,
        max_tokens: int | None,
        system: str | None,
        reasoning_effort: ReasoningEffort | None = None,
        thinking: ThinkingMode | None = None,
        pinned: bool = False,
        tool_plan: ToolPlan | None = None,
        temperature: float | None = None,
    ) -> dict[str, Any]:
        """Request kwargs shared by complete / stream / stream_turn. No Claude model is sent a sampling parameter:
        the API version of the 2.x SDK (2026-10-21) rejects `temperature` on every one, so a caller's value stops
        here. The SDK has no `temperature` keyword any more, so a compatible endpoint serving a model outside
        Claude's naming scheme (DeepSeek, Kimi, a LiteLLM route) is sent it in `extra_body`, as before the upgrade.

        With a `tool_plan`, on an endpoint and model that take mid-conversation tool changes (deferred mode),
        every registered tool is declared (`tools` is not read) and the tools each message surfaced follow it
        as addition messages; otherwise the request declares `tools`, the conversation's list."""
        model = model or self._default_model
        caps = endpoint_capabilities(self._settings, self._provider_name)
        deferrable: frozenset[str] | None = None  # None: list mode
        if tool_plan is not None and caps.tool_changes and takes_tool_changes(model):
            tools = _declared(tool_plan)
            deferrable = frozenset(tool["name"] for tool in tools if _deferred(tool))
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens or self._default_max_tokens,
            "messages": self._convert_messages(messages, model, deferrable),
        }
        if any(_has_compaction(message) for message in kwargs["messages"]):
            kwargs["betas"] = [COMPACTION_BETA]  # every request that carries the signed block needs it
        # A block that carries its range's tool changes (`[]` when none changed; the server adds them in list mode
        # too) is sent back unchanged, and the API takes the field only with the inline-tools beta. While the
        # endpoint takes the beta the block is replayed (see `_convert_messages`), so the request carries it
        if any(_carries_tool_changes(message) for message in kwargs["messages"]):
            kwargs["betas"] = [*kwargs.get("betas", []), TOOL_CHANGES_BETA]
        # A per-call value (voice, summary) replaces the global setting; None keeps it.
        reasoning = resolve_and_warn(
            ReasoningWire.ANTHROPIC,
            model,
            self._reasoning_effort if reasoning_effort is None else reasoning_effort,
            self._thinking if thinking is None else thinking,
            pinned=pinned,
        )
        kwargs.update(self._cached(tools, system))
        kwargs.update(reasoning.fragment)
        if caps.drop_block and thinking_is_bound(model, reasoning):
            # Earlier thinking goes back to the model, and a block that no longer fits its history is
            # dropped by the API instead of failing the request (the strict flag makes it fail, for tests)
            behavior = "error" if self._settings.strict_thinking_binding else "drop_block"
            kwargs["thinking"] = {
                **kwargs.get("thinking", {"type": "adaptive"}),
                "block_binding": {"prefix_mismatch_behavior": behavior},
            }
            kwargs["betas"] = [*kwargs.get("betas", []), BINDING_BETA]
        if deferrable is not None and TOOL_CHANGES_BETA not in kwargs.get("betas", []):
            kwargs["betas"] = [*kwargs.get("betas", []), TOOL_CHANGES_BETA]
        if self._provider_name != "anthropic" and endpoint_takes_temperature(model):
            kwargs["extra_body"] = {"temperature": self._default_temperature if temperature is None else temperature}
        return kwargs

    def defers_tools(self) -> bool:
        """Whether a request for the default model takes its tools deferred: an endpoint that takes
        mid-conversation tool changes (`anthropic` itself for now) and a model on the allow-list."""
        caps = endpoint_capabilities(self._settings, self._provider_name)
        return caps.tool_changes and takes_tool_changes(self._default_model)

    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,  # sent only to a compatible endpoint serving a non-Claude name
        system: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        thinking: ThinkingMode | None = None,
        pinned: bool = False,
        tool_plan: ToolPlan | None = None,
    ) -> LLMResponse:
        for attempt in range(MAX_TRIES):
            caps = endpoint_capabilities(self._settings, self._provider_name)
            kwargs = self._build_kwargs(
                messages, tools, model, max_tokens, system, reasoning_effort, thinking, pinned, tool_plan, temperature
            )
            try:
                response: Message = await self._call_with_retry(kwargs)
            except anthropic.APIStatusError as e:
                learned = learn_from_error(self._settings, self._provider_name, e, caps, kwargs.get("betas", ()))
                if learned and attempt < MAX_TRIES - 1:
                    continue  # the endpoint rejected a beta: the same request goes without it (see learn_from_error)
                message = f"Anthropic API error: {e.status_code} {e.message}"
                wire = wire_tag(self._provider_name, kwargs["model"])
                raise LLMError(message, retryable=_transient(e), wire=wire) from e
            except anthropic.APIConnectionError as e:
                raise LLMError(f"Anthropic connection error: {e}") from e
            break

        result = self._parse_response(response)
        result.provider = self._provider_name
        result.request_model = kwargs["model"]
        result.wire = wire_tag(self._provider_name, kwargs["model"])
        return result

    async def stream_turn(
        self,
        messages: list[LLMMessage],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,  # sent only to a compatible endpoint serving a non-Claude name
        system: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        thinking: ThinkingMode | None = None,
        tool_plan: ToolPlan | None = None,
    ) -> AsyncIterator[StreamTurnEvent]:
        """True single-generation streaming (Sprint 5): text deltas arrive as
        the model writes; the final message (tool calls + usage) comes from the
        same stream — tools are never lost, nothing is generated twice.

        A 429 before the first event is retried as `complete()` retries it; once
        text has been yielded nothing is retried, since the caller already has it."""
        attempts = rate_limit_attempts()
        attempt = 0
        learned = 0  # the retries a rejected beta has cost (at most `MAX_TRIES - 1`)
        while attempt < attempts:
            caps = endpoint_capabilities(self._settings, self._provider_name)
            kwargs = self._build_kwargs(
                messages,
                tools,
                model,
                max_tokens,
                system,
                reasoning_effort,
                thinking,
                tool_plan=tool_plan,
                temperature=temperature,
            )
            started = False
            try:
                async with self._messages_api(kwargs).stream(**kwargs) as stream:
                    async for text in stream.text_stream:
                        started = True
                        yield StreamTurnEvent(text=text)
                    final: Message = await stream.get_final_message()
                break
            except anthropic.RateLimitError as e:
                retry_after = float(e.response.headers.get("retry-after", "5"))
                if started or attempt == attempts - 1:
                    raise LLMRateLimitError(retry_after=retry_after) from e
                wait = rate_limit_backoff(retry_after, attempt)
                logger.warning("Rate limited, retrying in %.1fs (attempt %d)", wait, attempt + 1)
                await asyncio.sleep(wait)
                attempt += 1
            except anthropic.APIStatusError as e:
                if (
                    not started
                    and learn_from_error(self._settings, self._provider_name, e, caps, kwargs.get("betas", ()))
                    and learned < MAX_TRIES - 1
                ):
                    learned += 1
                    continue  # the endpoint rejected a beta: the same turn streams without it (see learn_from_error)
                message = f"Anthropic stream error: {e.status_code} {e.message}"
                wire = wire_tag(self._provider_name, kwargs["model"])
                raise LLMError(message, retryable=_transient(e), wire=wire) from e
            except anthropic.APIConnectionError as e:
                raise LLMError(f"Anthropic connection error: {e}") from e

        result = self._parse_response(final)
        result.provider = self._provider_name
        result.request_model = kwargs["model"]
        result.wire = wire_tag(self._provider_name, kwargs["model"])
        yield StreamTurnEvent(response=result)

    async def compact(
        self,
        messages: list[LLMMessage],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        system: str | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        thinking: ThinkingMode | None = None,
        tool_plan: ToolPlan | None = None,
    ) -> LLMResponse:
        """Ask the server to summarize `messages` (on-demand compaction).

        The request is the one a normal turn sends for the same arguments (model, thinking,
        system, tools, tool plan, messages) plus the `compaction` parameter and its beta, so the prompt is
        a cache read and the thinking in the turns kept after the block stays valid. A deferred turn's plan
        gives the same declared tools and additions (when the endpoint and model still take them). The call
        runs with the provider's default `max_tokens` (it caps the summary and any thinking
        before it). A summary comes back as `stop_reason == "compaction"` with the block in `raw`.
        """
        for attempt in range(MAX_TRIES):
            kwargs = self._build_kwargs(
                messages, tools, model, None, system, reasoning_effort, thinking, tool_plan=tool_plan
            )
            kwargs["betas"] = [COMPACTION_BETA, *(b for b in kwargs.get("betas", []) if b != COMPACTION_BETA)]
            kwargs["extra_body"] = {**kwargs.get("extra_body", {}), **_COMPACTION_PARAMETER}
            caps = endpoint_capabilities(self._settings, self._provider_name)
            try:
                response: Message = await self._call_with_retry(kwargs)
            except anthropic.APIStatusError as e:
                # A rejected beta is learned from. Another feature going (the binding, the tool changes) means the
                # request is asked again without it; the compaction going leaves nothing to ask, and the call fails
                # (the Compactor then uses the summary model)
                learned = learn_from_error(self._settings, self._provider_name, e, caps, kwargs["betas"])
                if learned and self._takes_compaction() and attempt < MAX_TRIES - 1:
                    continue
                message = f"Anthropic API error: {e.status_code} {e.message}"
                raise LLMError(message, retryable=_transient(e)) from e
            except anthropic.APIConnectionError as e:
                raise LLMError(f"Anthropic connection error: {e}") from e
            break

        result = self._parse_response(response)
        result.provider = self._provider_name
        result.request_model = kwargs["model"]
        result.wire = wire_tag(self._provider_name, kwargs["model"])
        if (billed := _compaction_counts(response.usage)) is not None:
            # No reply was generated: the top-level counts are 0, the call is in `usage.iterations`
            result.input_tokens = billed["input_tokens"]
            result.cache_write_5m_tokens = billed["cache_write_5m_tokens"]
            result.cache_write_1h_tokens = billed["cache_write_1h_tokens"]
            result.cache_read_tokens = billed["cache_read_tokens"]
            result.output_tokens = billed["output_tokens"]
        return result

    # ── Internal ─────────────────────────────────────────

    def _messages_api(self, kwargs: dict[str, Any]) -> Any:
        """The SDK's Messages namespace for a request: the beta one when it carries betas."""
        client = self._request_client()
        return client.beta.messages if "betas" in kwargs else client.messages

    async def _call_with_retry(self, kwargs: dict[str, Any]) -> Message:
        """Call API with exponential backoff on rate limits.

        The request is streamed although only the final message is used: the
        SDK refuses a non-streaming request whose max_tokens could keep it
        running past its 10-minute timeout (anything above ~21k tokens, less
        for some models), and a streamed one has no such limit.
        """
        attempts = rate_limit_attempts()
        for attempt in range(attempts):
            try:
                async with self._messages_api(kwargs).stream(**kwargs) as stream:
                    result: Message = await stream.get_final_message()
                return result
            except anthropic.RateLimitError as e:
                retry_after = float(e.response.headers.get("retry-after", "5"))
                if attempt == attempts - 1:
                    raise LLMRateLimitError(retry_after=retry_after) from e
                wait = rate_limit_backoff(retry_after, attempt)
                logger.warning("Rate limited, retrying in %.1fs (attempt %d)", wait, attempt + 1)
                await asyncio.sleep(wait)
        raise LLMError("Exhausted retries")  # unreachable but satisfies type checker

    def _takes_compaction(self) -> bool:
        """Whether the endpoint takes the compaction beta now (listed, and not switched off by an error). A
        stored compaction block is sent as its summary text when it does not."""
        return endpoint_capabilities(self._settings, self._provider_name).server_compaction

    def _takes_tool_changes(self) -> bool:
        """Whether the endpoint has not switched the inline-tools beta off by an error. Unlike deferred mode, it is
        not limited to `tool_changes_providers` or the model allow-list. It decides whether a stored compaction
        block carrying `tool_changes` goes back as the endpoint returned it, so it only answers for an endpoint that
        takes betas: callers ask it after `replayable_raw` and `_takes_compaction` have allowed the block."""
        return not SWITCHES.is_off(self._provider_name, Feature.TOOL_CHANGES)

    def _convert_messages(
        self, messages: list[LLMMessage], model: str, deferrable: frozenset[str] | None = None
    ) -> list[dict[str, Any]]:
        """Convert unified messages to Anthropic API format.

        An assistant message goes back as the provider's own output (thinking included) while it
        was produced by this provider and model (see `llm.replay`); any other is rebuilt from its
        text and tool calls.

        In deferred mode (`deferrable` is the set of tools declared deferred) the tools the messages surfaced
        (`LLMMessage.tool_additions`) follow the run of user messages that holds them as one system-role message
        of `tool_addition` blocks, in place on every request: after the merged run, so a system message is only
        ever followed by an assistant message or by nothing (see `_place_additions`). In list mode (`None`) the
        records are not sent.
        """
        wire = wire_tag(self._provider_name, model)
        result: list[dict[str, Any]] = []
        carried: list[str] = []  # the tools the message converted last surfaced
        for msg in messages:
            _tag_last(result, carried)
            carried = list(msg.tool_additions) if deferrable is not None else []
            if msg.role == MessageRole.SYSTEM:
                # A server compaction's block goes back as the API returned it, as an assistant message of
                # its own, while this wire produced it, and only as the first message of the request: the
                # API takes one block and answers 400 `compaction_block_misplaced` to messages in front of
                # it. A later one (a history joined from two, by an identity rename) is read as text.
                replayed = replayable_raw(msg, wire) if self._takes_compaction() and not result else None
                if (
                    replayed is not None
                    and any(_has_tool_changes(b) for b in replayed)
                    and not self._takes_tool_changes()
                ):
                    # Its tool changes need the inline-tools beta, which the endpoint rejected: the block can't
                    # be edited (the signature covers it), so it is read as its summary text
                    replayed = None
                if replayed is not None:
                    result.append({"role": "assistant", "content": replayed})
                    continue
                # A history summary (the system prompt is the `system` parameter): sent as a
                # user text block of its own, merged with the next user turn below
                result.append({"role": "user", "content": [{"type": "text", "text": msg.content}]})
                continue

            if msg.role == MessageRole.TOOL_RESULT:
                block: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": msg.tool_call_id,
                    "content": msg.content,
                }
                if msg.is_error:
                    block["is_error"] = True
                result.append({"role": "user", "content": [block]})
                continue

            if msg.role == MessageRole.ASSISTANT:
                replayed = replayable_raw(msg, wire)
                if replayed is not None and _tool_use_ids(replayed) != [tc.id for tc in msg.tool_calls]:
                    replayed = None  # edited since its response (pair repair dropped a call): rebuilt instead
                # Only `compact()` asks for a compaction block today, and it is stored as a SYSTEM message. One in
                # an assistant's output would need the compaction and inline-tools betas: rebuilt unless both are taken
                if (
                    replayed is not None
                    and any(_has_tool_changes(b) for b in replayed)
                    and not (self._takes_compaction() and self._takes_tool_changes())
                ):
                    replayed = None
                # Thinking with nothing after it is not sent: an assistant message holding
                # only thinking is never valid
                if replayed is not None and not all(_is_thinking(b) for b in replayed):
                    result.append({"role": "assistant", "content": replayed})
                    continue
                if msg.tool_calls:
                    content_blocks: list[dict[str, Any]] = []
                    if msg.content:
                        content_blocks.append({"type": "text", "text": msg.content})
                    for tc in msg.tool_calls:
                        content_blocks.append(
                            {
                                "type": "tool_use",
                                "id": tc.id,
                                "name": tc.name,
                                "input": tc.arguments,
                            }
                        )
                    result.append({"role": "assistant", "content": content_blocks})
                    continue

            # Standard text or text+image, after Pincer's context block when there is one
            if msg.images or msg.context:
                content_parts: list[dict[str, Any]] = []
                if msg.context:
                    content_parts.append({"type": "text", "text": msg.context})
                for img in msg.images:
                    content_parts.append(
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": img.media_type,
                                "data": img.data,
                            },
                        }
                    )
                if msg.content:
                    content_parts.append({"type": "text", "text": msg.content})
                result.append({"role": msg.role.value, "content": content_parts})
            else:
                result.append({"role": msg.role.value, "content": msg.content})

        _tag_last(result, carried)
        return _place_additions(self._validate_api_messages(result), deferrable)

    @staticmethod
    def _validate_api_messages(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Enforce Anthropic constraints on the converted message list.

        Rules:
        1. Every assistant message containing tool_use blocks must be
           immediately followed by user message(s) with matching tool_result
           blocks for ALL tool_use IDs.
        2. Consecutive same-role messages are merged (Anthropic rejects them).
        3. The first non-system message must be role=user (a server compaction block excepted).
        """
        if not messages:
            return messages

        # Pass 1: collect tool_use IDs that have matching tool_result
        result_ids: set[str] = set()
        for msg in messages:
            if msg["role"] == "user" and isinstance(msg.get("content"), list):
                for block in msg["content"]:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        result_ids.add(block["tool_use_id"])

        # Pass 2: strip assistant tool_use messages whose IDs lack results
        cleaned: list[dict[str, Any]] = []
        for msg in messages:
            if msg["role"] == "assistant" and isinstance(msg.get("content"), list):
                blocks = msg["content"]
                has_tool_use = any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks)
                if has_tool_use:
                    surviving = [
                        b
                        for b in blocks
                        if not (isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id") not in result_ids)
                    ]
                    if all(_is_thinking(b) for b in surviving):  # thinking alone is never sent
                        logger.debug("Dropping assistant message: all tool_use blocks orphaned")
                        continue
                    if len(surviving) != len(blocks):
                        logger.debug(
                            "Stripped %d orphaned tool_use blocks from assistant message",
                            len(blocks) - len(surviving),
                        )
                    msg = {**msg, "content": surviving}

            # Strip orphaned tool_result (no matching tool_use)
            if msg["role"] == "user" and isinstance(msg.get("content"), list):
                blocks = msg["content"]
                has_tool_result = any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks)
                if has_tool_result:
                    use_ids: set[str] = set()
                    for prev in cleaned:
                        if prev["role"] == "assistant" and isinstance(prev.get("content"), list):
                            for b in prev["content"]:
                                if isinstance(b, dict) and b.get("type") == "tool_use":
                                    use_ids.add(b["id"])
                    surviving = [
                        b
                        for b in blocks
                        if not (
                            isinstance(b, dict)
                            and b.get("type") == "tool_result"
                            and b.get("tool_use_id") not in use_ids
                        )
                    ]
                    if not surviving:
                        continue
                    msg = {**msg, "content": surviving}

            cleaned.append(msg)

        # Pass 3: merge consecutive same-role messages
        merged: list[dict[str, Any]] = []
        for msg in cleaned:
            if merged and merged[-1]["role"] == msg["role"] and not _has_compaction(merged[-1]):
                prev = merged[-1]
                prev_content = prev["content"]
                cur_content = msg["content"]
                if isinstance(prev_content, str) and isinstance(cur_content, str):
                    merged[-1] = {**prev, "content": prev_content + "\n" + cur_content}
                elif isinstance(prev_content, list) and isinstance(cur_content, list):
                    merged[-1] = {**prev, "content": prev_content + cur_content}
                elif isinstance(prev_content, str) and isinstance(cur_content, list):
                    merged[-1] = {**prev, "content": [{"type": "text", "text": prev_content}] + cur_content}
                elif isinstance(prev_content, list) and isinstance(cur_content, str):
                    merged[-1] = {**prev, "content": prev_content + [{"type": "text", "text": cur_content}]}
                if surfaced := [*prev.get(_SURFACED, []), *msg.get(_SURFACED, [])]:
                    merged[-1] = {**merged[-1], _SURFACED: surfaced}
            else:
                merged.append(msg)

        # Pass 4: ensure first message is role=user (the compaction block goes first, as the API wants it)
        if merged and merged[0]["role"] != "user" and not _has_compaction(merged[0]):
            merged.insert(0, {"role": "user", "content": "(continuing conversation)"})

        return merged

    def _parse_response(self, response: Message | BetaMessage) -> LLMResponse:
        """Parse an Anthropic Message (or beta Message) into unified LLMResponse."""
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        raw: list[dict[str, Any]] = []

        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
                raw.append({"type": "text", "text": block.text})
            elif block.type == "thinking":
                raw.append({"type": "thinking", "thinking": block.thinking, "signature": block.signature})
            elif block.type == "redacted_thinking":
                raw.append({"type": "redacted_thinking", "data": block.data})
            elif block.type == "tool_use":
                call = ToolCall(
                    id=block.id,
                    name=block.name,
                    arguments=dict(block.input) if isinstance(block.input, dict) else {},
                )
                tool_calls.append(call)
                raw.append({"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments})
            else:  # a block type Pincer does not read, kept as the API sent it
                raw.append(block.model_dump(mode="json", exclude_none=True))

        return LLMResponse(
            content="\n".join(text_parts),
            tool_calls=tool_calls,
            model=response.model,
            stop_reason=response.stop_reason or "",
            **_usage_counts(response.usage),
            raw=raw,
            thinking_dropped=_thinking_dropped(response),
        )


def _deferred(tool: dict[str, Any]) -> bool:
    return bool(tool.get("defer_loading"))


def _declared(plan: ToolPlan) -> list[dict[str, Any]]:
    """Every registered tool in registry order, the ones outside the core set deferred: the same list on every
    request of a conversation, whatever it has surfaced."""
    return [tool if tool["name"] in plan.core else {**tool, "defer_loading": True} for tool in plan.registry]


def _tag_last(converted: list[dict[str, Any]], surfaced: list[str]) -> None:
    """Tag the message converted last with the tools its source message surfaced (each message converts to
    exactly one dict)."""
    if surfaced and converted:
        converted[-1] = {**converted[-1], _SURFACED: surfaced}


def _place_additions(messages: list[dict[str, Any]], deferrable: frozenset[str] | None) -> list[dict[str, Any]]:
    """The validated messages without their tags, each run of user messages followed by one system message that
    surfaces what the run's messages recorded (`_addition_message`), less what an earlier one already surfaced.

    The validator has merged every run by now, so a system message lands only where an assistant message or
    the end of the request comes next, which is the one place the API takes it. A tag on a message that goes
    out as an assistant (a compaction block) is dropped: a system message after it would face a user turn."""
    placed: list[dict[str, Any]] = []
    seen: set[str] = set()  # a tool is surfaced once in the whole request, where the model first reads it
    for message in messages:
        names = [name for name in message.get(_SURFACED, []) if name not in seen]
        if _SURFACED in message:
            message = {key: value for key, value in message.items() if key != _SURFACED}
        placed.append(message)
        if deferrable is not None and message["role"] == "user" and (surfaced := _addition_message(names, deferrable)):
            placed.append(surfaced)
            seen.update(block["tool"]["name"] for block in surfaced["content"])
    return placed


def _addition_message(names: Iterable[str], deferrable: frozenset[str]) -> dict[str, Any] | None:
    """The system message that surfaces `names`, or None when none of them can be: a tool appears once, in
    the order given, and only if it is declared deferred in this request (a core tool is already in front of
    the model, and the API answers 400 to a reference to a tool it was not given)."""
    declared = [name for name in dict.fromkeys(names) if name in deferrable]
    if not declared:
        return None
    blocks = [{"type": "tool_addition", "tool": {"type": "tool_reference", "name": name}} for name in declared]
    return {"role": "system", "content": blocks}


def _transient(error: anthropic.APIStatusError) -> bool:
    """Whether a failed request is worth asking again: by its HTTP status, or by its error type. An
    error the API reports inside a stream (``event: error``) carries the stream's status, 200, so
    only its type tells an overload from a bad request. Such a ``rate_limit_error`` is not an
    ``anthropic.RateLimitError``, so it skips the 429 backoff: only the router asks again."""
    return transient_status(error.status_code) or anthropic_error_field(error, "type") in _TRANSIENT_ERROR_TYPES


def _input_transformations(response: Message | BetaMessage) -> list[dict[str, Any]]:
    """What the API reports it changed in the request (`input_transformations`), as plain dicts of every type.
    On the beta Message of the 2.x SDK it is a typed field (it lived in `model_extra` before, which is now
    empty there: reading that would report no drop, ever); a plain Message keeps it as an extra, and `getattr`
    reaches both. A malformed value reads as none."""
    entries = getattr(response, "input_transformations", None)
    if not isinstance(entries, list):
        return []
    return [
        entry.model_dump(mode="json", exclude_none=True) if hasattr(entry, "model_dump") else dict(entry)
        for entry in entries
        if hasattr(entry, "model_dump") or isinstance(entry, dict)
    ]


def _thinking_dropped(response: Message | BetaMessage) -> list[ThinkingDrop]:
    """The thinking blocks the API reports it dropped from the request. Entries of another type (a mismatch it
    allowed, or a kind that arrives later) are not drops and not Pincer's to read."""
    return [
        ThinkingDrop(path=str(entry.get("path", "")), reason=str(entry.get("reason", "")))
        for entry in _input_transformations(response)
        if entry.get("type") == "thinking_dropped"
    ]


def _usage_counts(usage: Usage | BetaUsage | BetaCompactionIterationUsage) -> TokenCounts:
    """The token counts of an Anthropic `usage`: `input_tokens` is already
    uncached input. Cache writes are split by TTL; an endpoint that reports only their
    total (no `cache_creation`) wrote at the default TTL, 5 minutes."""
    written = usage.cache_creation_input_tokens or 0
    by_ttl = usage.cache_creation
    return TokenCounts(
        input_tokens=usage.input_tokens,
        cache_write_5m_tokens=by_ttl.ephemeral_5m_input_tokens if by_ttl is not None else written,
        cache_write_1h_tokens=by_ttl.ephemeral_1h_input_tokens if by_ttl is not None else 0,
        cache_read_tokens=usage.cache_read_input_tokens or 0,
        output_tokens=usage.output_tokens,
    )


def _compaction_counts(usage: Usage | BetaUsage) -> TokenCounts | None:
    """What a compaction call was billed: the sum of the `compaction` entries of `usage.iterations`
    (the beta usage reports them; the top-level counts are 0). None when it reports none."""
    entries = [e for e in getattr(usage, "iterations", None) or [] if e.type == "compaction"]
    if not entries:
        return None
    counts = [_usage_counts(entry) for entry in entries]
    return TokenCounts(
        input_tokens=sum(c["input_tokens"] for c in counts),
        cache_write_5m_tokens=sum(c["cache_write_5m_tokens"] for c in counts),
        cache_write_1h_tokens=sum(c["cache_write_1h_tokens"] for c in counts),
        cache_read_tokens=sum(c["cache_read_tokens"] for c in counts),
        output_tokens=sum(c["output_tokens"] for c in counts),
    )


def _tool_use_ids(blocks: list[dict[str, Any]]) -> list[str]:
    return [b["id"] for b in blocks if b.get("type") == "tool_use"]


def _has_tool_changes(block: Any) -> bool:
    """A compaction block that carries `tool_changes` (even `[]`), which the API takes only with the inline-tools
    beta."""
    return isinstance(block, dict) and block.get("type") == "compaction" and "tool_changes" in block


def _carries_tool_changes(message: dict[str, Any]) -> bool:
    """A message whose compaction block carries `tool_changes`."""
    content = message.get("content")
    return isinstance(content, list) and any(_has_tool_changes(b) for b in content)


def _has_compaction(message: dict[str, Any]) -> bool:
    """A message that carries a server compaction block, which the API takes as a message of its own."""
    content = message.get("content")
    return isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "compaction" for b in content)


def _is_thinking(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") in _THINKING_TYPES
