"""
Abstract LLM provider interface and unified message types.

All providers must implement this interface so the Agent core
never depends on Anthropic/OpenAI specifics.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from abc import ABC, abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, Self, TypedDict

from pincer.config.pricing import TokenUsage

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator, Mapping
    from datetime import datetime

    from pincer.config.llm import ReasoningEffort, ThinkingMode

# The stop reason every provider reports when the output hit max_tokens
STOP_REASON_MAX_TOKENS = "max_tokens"
# The stop reason of a compaction call that returned a compaction block or item (and no reply)
STOP_REASON_COMPACTION = "compaction"
# A rate-limited (429) request is sent this many times in all, by complete() and by stream_turn()
# before its first event; the wait doubles each time, up to the cap
RATE_LIMIT_ATTEMPTS = 3
_RATE_LIMIT_MAX_WAIT_S = 60.0
# False while the router sends a request that fails over on a 429 (Q23: fail over first): set by
# the router around one provider call, read by the providers before their first request
_rate_limit_retries: ContextVar[bool] = ContextVar("pincer_rate_limit_retries", default=True)
# Where the requests of the current conversation get their prompt cache key (issue #357, Q21):
# set by the agent around a turn, read by providers that route on it (OpenAI's prompt_cache_key)
_prompt_cache_key_source: ContextVar[Callable[[], str] | None] = ContextVar("pincer_prompt_cache_key", default=None)


@contextmanager
def prompt_cache_session(key: Callable[[], str]) -> Iterator[None]:
    """Requests made inside get the conversation's cache key from ``key``, called only when a
    provider asks for it (so a key is minted only for a provider that sends one)."""
    token = _prompt_cache_key_source.set(key)
    try:
        yield
    finally:
        try:
            _prompt_cache_key_source.reset(token)
        except ValueError:  # an async generator closed from another context: just clear it there
            _prompt_cache_key_source.set(None)


def prompt_cache_key() -> str:
    """The current conversation's prompt cache key; "" outside a conversation."""
    source = _prompt_cache_key_source.get()
    return source() if source is not None else ""


@contextmanager
def rate_limit_retries(enabled: bool) -> Iterator[None]:
    """Requests made inside retry a 429 (``enabled``) or raise it at once, SDK retries included,
    so the router can fail over without waiting. Never hold it across a yield: the consumer of
    a stream would run with it set."""
    token = _rate_limit_retries.set(enabled)
    try:
        yield
    finally:
        _rate_limit_retries.reset(token)


def rate_limit_attempts() -> int:
    """How many times a provider sends a rate-limited request: ``RATE_LIMIT_ATTEMPTS``, or 1
    inside ``rate_limit_retries(False)``."""
    return RATE_LIMIT_ATTEMPTS if _rate_limit_retries.get() else 1


class MessageRole(StrEnum):
    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL_RESULT = "tool_result"


@dataclass(frozen=True, slots=True)
class ImageContent:
    """Base64-encoded image to send to the LLM."""

    # Never in a repr or a log: a photo is megabytes
    data: str = field(repr=False)  # base64 string
    media_type: str  # e.g. "image/jpeg"
    # SHA-256 (hex) of the decoded bytes: the key the session's image store files it under.
    # Filled from `data` when not given; left empty when `data` is not valid base64.
    sha256: str = ""

    def __post_init__(self) -> None:
        if not self.sha256:
            try:
                digest = hashlib.sha256(base64.b64decode(self.data, validate=True)).hexdigest()
            except (binascii.Error, ValueError):
                return
            object.__setattr__(self, "sha256", digest)

    @classmethod
    def from_bytes(cls, raw: bytes, media_type: str) -> ImageContent:
        return cls(data=base64.b64encode(raw).decode(), media_type=media_type, sha256=hashlib.sha256(raw).hexdigest())

    def to_ref(self) -> dict[str, str]:
        """What a stored message keeps of the image: where its bytes are filed, not the bytes."""
        return {"sha256": self.sha256, "media_type": self.media_type}


@dataclass(frozen=True, slots=True)
class ThinkingDrop:
    """One thinking block the provider dropped from a request (an Anthropic ``input_transformations``
    entry): where it sat in the request, and why. Never the block's content."""

    path: str  # e.g. "messages.1.content.0"
    reason: str  # e.g. "prefix_binding_mismatch"


@dataclass(frozen=True, slots=True)
class StoredRow:
    """Where a message of a history is stored: its `pincer_session_messages` row's id and creation time,
    to the millisecond. The id is a UUIDv7 carrying that millisecond; a history is ordered by both.

    No id for a message read from a session under an older key: it keeps its time, and its next save
    gives it a row of this session's."""

    id: str | None
    created_at: datetime


@dataclass(slots=True)
class LLMMessage:
    """Unified message format for all providers."""

    role: MessageRole
    content: str = ""
    images: list[ImageContent] = field(default_factory=list)
    tool_call_id: str | None = None  # For tool_result messages
    # A tool_result that closes a call which never ran to its end (an interrupted turn), sent as an
    # error result. Real tool errors carry no flag: their text says it.
    is_error: bool = False
    tool_calls: list[ToolCall] = field(default_factory=list)  # From assistant
    # An assistant message's provider output verbatim (Anthropic: the whole `content` array, thinking
    # included), replayed on later requests while `wire` matches the target (see `llm.replay`). Saved
    # with the session; never in a repr or a log.
    raw: list[dict[str, Any]] = field(default_factory=list, repr=False)
    # "<provider name>:<model>" that produced `raw`; "" when there is none
    wire: str = ""
    # Pincer's per-turn context for a user message (recalled memories, the current time), kept out
    # of the system prompt so that stays identical for the whole conversation. Sent as its own text
    # block before the user's words, saved with the session and replayed as it was; never shown
    # to people as history (the user's words are `content`).
    context: str = ""
    # The tools surfaced with this message, by name: on a user message or a tool result, the tools the model was
    # given from here on in deferred mode (a system-role `tool_addition` message after it, see `llm.anthropic_common`).
    # Written on every wire whenever the tool selector applies, so a conversation that fails over keeps its record;
    # a wire that does not defer ignores it. Saved with the session, never shown to people as history.
    tool_additions: list[str] = field(default_factory=list)
    # The row the message is stored as, set by the session store when the message is saved or loaded;
    # None before. Not in `to_dict`, not compared. A message built to replace another in a history (a
    # tool-pair repair) takes it over, so it keeps that message's place instead of moving to the end.
    stored: StoredRow | None = field(default=None, repr=False, compare=False)
    # A hash of `raw` as saved, kept after the first time a save works it out (`core.session`): a
    # history's raw output is most of its size, and every save compares each message with its row. Not
    # saved, not compared; assumes `raw` is not edited once the message is in a history, as `raw_chars`.
    raw_hash: int | None = field(default=None, init=False, repr=False, compare=False)
    # `core.compaction`'s count of the characters `raw` adds to a request, kept after the first time it is
    # worked out: a stored message does not change, and the history is sized after every request. Not saved,
    # not compared; assumes `raw` is not edited once the message is in a history.
    raw_chars: int | None = field(default=None, init=False, repr=False, compare=False)
    # The same for the compaction item of a compacted window, which an earlier window of a history does not send.
    compaction_chars: int | None = field(default=None, init=False, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        """Minimal dict for session storage (JSON-serializable)."""
        d: dict[str, Any] = {"role": self.role.value, "content": self.content}
        if self.tool_call_id:
            d["tool_call_id"] = self.tool_call_id
        if self.is_error:
            d["is_error"] = True
        if self.tool_calls:
            d["tool_calls"] = [tc.to_dict() for tc in self.tool_calls]
        if any(image.sha256 for image in self.images):
            d["images"] = [image.to_ref() for image in self.images if image.sha256]
        if self.context:
            d["context"] = self.context
        if self.tool_additions:
            d["tool_additions"] = list(self.tool_additions)
        if self.raw:
            d["raw"] = self.raw
        if self.wire:
            d["wire"] = self.wire
        return d

    @classmethod
    def from_response(cls, response: LLMResponse, *, content: str | None = None) -> LLMMessage:
        """The assistant message a response becomes in the history: its text and tool calls, and the
        provider's output verbatim (`raw`) with the wire that produced it. ``content`` replaces the
        response's text where the saved reply differs from it."""
        return cls(
            role=MessageRole.ASSISTANT,
            content=response.content if content is None else content,
            tool_calls=list(response.tool_calls),
            raw=list(response.raw),
            wire=response.wire,
        )

    @classmethod
    def from_dict(cls, d: dict[str, Any], images: Mapping[str, ImageContent] | None = None) -> LLMMessage:
        """A stored message. Its image refs are resolved from `images` (the session's image store,
        by sha256); a ref the store has no bytes for is left out."""
        tool_calls = [ToolCall.from_dict(tc) for tc in d.get("tool_calls", [])]
        found = images or {}
        return cls(
            role=MessageRole(d["role"]),
            content=d.get("content", ""),
            images=[found[ref["sha256"]] for ref in d.get("images", []) if ref.get("sha256") in found],
            tool_call_id=d.get("tool_call_id"),
            is_error=bool(d.get("is_error", False)),
            tool_calls=tool_calls,
            raw=list(d.get("raw", [])),
            wire=d.get("wire", ""),
            context=d.get("context", ""),
            tool_additions=list(d.get("tool_additions", [])),
        )


@dataclass(frozen=True, slots=True)
class ToolCall:
    """An LLM's request to invoke a tool."""

    id: str
    name: str
    arguments: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ToolCall:
        return cls(id=d["id"], name=d["name"], arguments=d["arguments"])


@dataclass(frozen=True, slots=True)
class ToolResult:
    """Result of a tool execution, to be sent back to the LLM."""

    tool_call_id: str
    content: str
    is_error: bool = False


class TokenCounts(TypedDict):
    """A provider's usage as `LLMResponse` keyword arguments (each leaf parses its own)."""

    input_tokens: int  # uncached
    cache_write_5m_tokens: int
    cache_write_1h_tokens: int
    cache_read_tokens: int
    output_tokens: int


@dataclass(slots=True)
class LLMResponse:
    """Unified response from any LLM provider."""

    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    model: str = ""
    provider: str = ""  # name of the provider that actually served this response
    # The model name Pincer sent, which prices the call; `model` is what the API reports
    # back (a dated snapshot, or the model behind an Azure deployment name)
    request_model: str = ""
    input_tokens: int = 0  # uncached input only; the cache counts below are the rest of the prompt
    output_tokens: int = 0
    stop_reason: str = ""
    # Prompt-cache usage: 0 when the provider doesn't report it
    cache_read_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    # The provider's output verbatim, in order (Anthropic: the `content` array), and the
    # "<provider name>:<model>" wire that produced it; see LLMMessage.raw
    raw: list[dict[str, Any]] = field(default_factory=list, repr=False)
    wire: str = ""
    # Thinking blocks the provider dropped from this request, for the caller to log
    thinking_dropped: list[ThinkingDrop] = field(default_factory=list)

    @property
    def has_tool_calls(self) -> bool:
        return len(self.tool_calls) > 0

    @property
    def usage(self) -> TokenUsage:
        """Every token type of this call, as it is priced and recorded."""
        return TokenUsage(
            input_tokens=self.input_tokens,
            cache_write_5m_tokens=self.cache_write_5m_tokens,
            cache_write_1h_tokens=self.cache_write_1h_tokens,
            cache_read_tokens=self.cache_read_tokens,
            output_tokens=self.output_tokens,
        )

    @property
    def truncated(self) -> bool:
        """The output stopped on max_tokens: its last block may be incomplete."""
        return self.stop_reason == STOP_REASON_MAX_TOKENS


def transient_status(status_code: int) -> bool:
    """An HTTP status worth asking again (Q24a), the set both SDKs retry: a request timeout (408),
    a conflict (409), a rate limit (429), an overload (529) or another server error (5xx). Any
    other 4xx is the request's own fault and would fail the same way. A transport timeout or a
    lost connection has no status and is deliberately not transient to the router (Q24a): on a
    call, asking again would only add dead air. The SDK still retries one itself on a request
    that runs with its retries, so a primary without failovers (or on its last try) is asked up
    to twice more, while a first try with failovers configured fails over at once instead."""
    return status_code in (408, 409, 429) or status_code >= 500


def rate_limit_backoff(retry_after: float, attempt: int) -> float:
    """Seconds to wait after the `attempt`-th (0-based) 429: retry_after·2^attempt, at most 60 s."""
    return min(retry_after * 2.0**attempt, _RATE_LIMIT_MAX_WAIT_S)


@dataclass(frozen=True, slots=True)
class StreamTurnEvent:
    """One event from ``BaseLLMProvider.stream_turn``: a text delta while the
    model generates, or (exactly once, last) the complete LLMResponse."""

    text: str = ""
    response: LLMResponse | None = None


@dataclass(frozen=True, slots=True)
class ToolPlan:
    """What a request needs to declare its tools once for the whole conversation (deferred mode), beside
    the `tools` list it is sent as today: `registry` is every registered tool, in registry order, and `core`
    the names declared normally (the default tools and the memory MCP server's); every other tool is declared
    deferred. The conversation's list stays the `tools` argument, so a wire that does not defer (OpenAI, a
    compatible endpoint, a model outside the allow-list) sends it as before."""

    registry: list[dict[str, Any]]
    core: frozenset[str]


class BaseLLMProvider(ABC):
    """Abstract interface every LLM provider must implement."""

    def defers_tools(self, model: str | None = None) -> bool:
        """Whether a request to this provider (for `model`, else its default) declares every tool once and
        surfaces the picks through addition messages, given a `ToolPlan`. False unless a provider says so; the
        router answers for its primary."""
        return False

    @abstractmethod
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
        tool_plan: ToolPlan | None = None,
    ) -> LLMResponse:
        """Send messages and get a complete response.

        ``pinned`` marks an internal structured call whose effort and thinking are fixed by
        Pincer, not the operator's: a value the model can't take is then logged at DEBUG only.
        ``tool_plan`` asks a provider that defers tools (``defers_tools``) to declare the whole registry
        once; every other provider sends ``tools`` and ignores it.
        """
        ...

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
        tool_plan: ToolPlan | None = None,
    ) -> AsyncIterator[StreamTurnEvent]:
        """Stream ONE turn: text tokens as they arrive, then the complete
        LLMResponse (with tool calls and usage) as the final event.

        Unlike ``complete()`` the caller sees text before generation finishes, and it
        never loses tool calls: the voice latency pipeline (Sprint 5) and the chat
        reply both rely on that.

        ``reasoning_effort`` and ``thinking`` (on every method) override the
        global settings for this call; ``None`` means the global setting.
        Providers translate them per model and drop what a model can't take.

        Default implementation falls back to ``complete()`` (one text event
        with the full content, then the response) so every provider works;
        providers with true incremental APIs override it.
        """
        # Given only when there is one: a provider's own `complete` may not know the keyword
        plan: dict[str, Any] = {} if tool_plan is None else {"tool_plan": tool_plan}
        response = await self.complete(
            messages,
            tools=tools,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            system=system,
            reasoning_effort=reasoning_effort,
            thinking=thinking,
            **plan,
        )
        if response.content:
            yield StreamTurnEvent(text=response.content)
        yield StreamTurnEvent(response=response)

    @abstractmethod
    async def close(self) -> None:
        """Clean up resources (HTTP clients, etc.)."""
        ...


class _SDKClient(Protocol):
    """What ``SDKClientProvider`` needs of an SDK client (AsyncAnthropic, AsyncOpenAI)."""

    def with_options(self, *, max_retries: int) -> Self: ...

    async def close(self) -> None: ...


class SDKClientProvider[C: _SDKClient](BaseLLMProvider):
    """A provider that sends through one SDK client, plus a copy of it without the SDK's own
    retries for requests inside ``rate_limit_retries(False)``, so a 429 fails over at once."""

    _client: C
    _no_retry_client: C

    def _set_client(self, client: C) -> None:
        """Send through ``client`` from now on. The no-retry copy shares its HTTP connection pool,
        so closing the client closes both. The previous client is not closed: a caller that
        replaces a client it has used closes it first."""
        self._client = client
        self._no_retry_client = client.with_options(max_retries=0)

    def _request_client(self) -> C:
        """The client for one request: the client, or inside ``rate_limit_retries(False)`` its
        no-retry copy."""
        return self._client if rate_limit_attempts() > 1 else self._no_retry_client

    async def close(self) -> None:
        await self._client.close()
