"""
MCP Sampling — LLM backend abstraction for MCP sampling requests.

MCP servers can ask the client connected to them to run LLM inference on their
behalf (server-initiated sampling). Pincer answers these requests from the servers
it connects to: `SamplingHandler.create_message` is each client session's
`sampling_callback` (see `MCPClientManager`). With sampling disabled no callback is
passed, so Pincer doesn't advertise the capability and the SDK refuses requests.

Sampling is disabled by default. Enable in pincer.toml::

    [mcp.server.sampling]
    enabled = true
    model = "claude-sonnet-5-5"
    budget_per_day = 5.00

The SamplingHandler wraps a LLMBackend and enforces:
- Daily budget limit (tracked in memory; resets at midnight UTC)
- Per-request token estimate-based cost tracking
- Sampling disabled flag (no-op when disabled)
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pincer.config.llm import STRUCTURED_CALL_EFFORT, STRUCTURED_CALL_THINKING
from pincer.exceptions import BudgetCheckFailedError, DailyBudgetReachedError
from pincer.llm.base import ImageContent, LLMMessage, MessageRole

if TYPE_CHECKING:
    from mcp.client.session import ClientRequestContext
    from mcp.types import CreateMessageRequestParams, CreateMessageResult, ErrorData

    from pincer.config.pricing import PriceTable
    from pincer.llm.base import BaseLLMProvider
    from pincer.llm.cost_tracker import CostTracker

logger = logging.getLogger("pincer.mcp.sampling")

SAMPLING_PROVIDER = "anthropic"  # standalone sampling calls the Anthropic API directly
# The image types the Anthropic API takes (the SDK's Base64ImageSourceParam.media_type)
_IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")
# When the spend can't be checked (or recorded): sampling fails closed, like an outbound dial
SAMPLING_BUDGET_UNCHECKED = "[Sampling: could not check the daily budget, request not sent]"
# When the configured sampling model has no price: its spend could never be counted
SAMPLING_MODEL_UNPRICED = (
    "[Sampling: no [pricing] entry for the sampling model {model!r} in pincer.toml / pincer.local.toml, "
    "request not sent]"
)


class SamplingRefusedError(Exception):
    """A sampling request refused before anything was sent; `reply` is what the client gets."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        super().__init__(reply)


class SamplingFailedError(SamplingRefusedError):
    """A sampling request the backend failed on (not a refusal); `reply` is what the client gets."""


# What the server is told when the backend failed: provider errors can carry URLs, org ids or key
# fragments, and the server is a third party, so the details stay in Pincer's log
SAMPLING_FAILED = "[Sampling error: the request failed]"

# The LLM API's stop reasons as MCP names them; one MCP has no name for passes through as is
_MCP_STOP_REASONS = {"end_turn": "endTurn", "max_tokens": "maxTokens", "stop_sequence": "stopSequence"}


@dataclass(frozen=True, slots=True)
class SamplingReply:
    """What a backend answered a sampling request with.

    Attributes:
        text:        The assistant's reply.
        model:       The model that answered; "" when the backend can't tell.
        stop_reason: Why generation stopped, in MCP's terms (`endTurn`, `maxTokens`, ...);
                     None when the backend can't tell.
        cost_usd:    What the call cost, priced from its input and output usage; None when
                     the backend can't price it (the handler then estimates it).
    """

    text: str
    model: str = ""
    stop_reason: str | None = None
    cost_usd: float | None = None


# ── LLM backend abstraction ────────────────────────────────────────────────────


class LLMBackend(ABC):
    """
    Abstract interface for an LLM that can process sampling requests.

    Implementors: AgentLLMBackend (embedded mode) and StandaloneLLMBackend.
    """

    @abstractmethod
    async def complete(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        max_tokens: int = 1024,
        system: str | None = None,
    ) -> SamplingReply:
        """
        Run LLM completion on *messages* and return the assistant's reply.

        Args:
            messages:   List of {"role": ..., "content": ...} dicts.
            model:      Model identifier override (or None to use backend default).
            max_tokens: Maximum tokens to generate.
            system:     The system prompt, or None.

        Returns:
            The reply, with the model that answered and why it stopped when known.

        Raises:
            SamplingRefusedError: the request was refused before anything was sent.
        """

    async def close(self) -> None:
        """Release what the backend holds (clients, the cost log); nothing by default."""
        return None


class AgentLLMBackend(LLMBackend):
    """
    LLM backend backed by the running Pincer agent's LLM router.

    Used in embedded mode to route sampling requests through the same
    LLM provider that the agent uses (inherits API key, rate limits, etc.).
    """

    def __init__(self, llm_router: Any) -> None:
        self._router = llm_router

    async def complete(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        max_tokens: int = 1024,
        system: str | None = None,
    ) -> SamplingReply:
        if system:
            messages = [{"role": MessageRole.SYSTEM.value, "content": system}, *messages]
        try:
            result: Any = await self._router.complete(messages, model=model, max_tokens=max_tokens)
            return SamplingReply(text=str(result), model=model or "")
        except AttributeError:
            # Fallback: try chat() / generate() depending on router interface
            response = await self._router.chat(messages)
            return SamplingReply(text=response if isinstance(response, str) else str(response), model=model or "")


class StandaloneLLMBackend(LLMBackend):
    """
    LLM backend that calls the Anthropic API directly (no agent required).

    Used in standalone mode. Every request goes through the daily budget check first
    and is recorded in the cost log after (`MeteredLLM`, issue #357); like the agent's
    other internal calls it pins its own effort and thinking, not the operator's.

    Only priced models are sent: a model the caller asks for that has no `[pricing]`
    entry would be billed but never counted, so the configured model is sent instead.

    Args:
        provider:      The Anthropic provider; the backend owns it and closes it.
        costs:         The initialized cost tracker; the backend owns it and closes it.
        default_model: Model to use when caller doesn't specify one, or asks for an unpriced one.
        prices:        The price table the cost log prices with.
    """

    def __init__(self, provider: BaseLLMProvider, costs: CostTracker, default_model: str, prices: PriceTable) -> None:
        from pincer.llm.cost_tracker import MeteredLLM

        self._provider = provider
        self._costs = costs
        self._llm = MeteredLLM(provider, costs, SAMPLING_PROVIDER)
        self._default_model = default_model
        self._prices = prices

    async def close(self) -> None:
        """Close the client and the cost log. Never raises: it runs in `run()`'s finally,
        where a raise would replace the error (or the CancelledError) that ended the server."""
        try:
            await self._provider.close()
        except Exception:
            logger.warning("MCP sampling: closing the Anthropic client failed", exc_info=True)
        finally:
            await self._costs.close()

    async def complete(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        max_tokens: int = 1024,
        system: str | None = None,
    ) -> SamplingReply:
        sent = model or self._default_model
        if sent not in self._prices:
            logger.info(
                "MCP sampling: no [pricing] entry for the requested model %r; using %r", sent, self._default_model
            )
            sent = self._default_model
        response = await self._llm.complete(
            _to_llm_messages(messages),
            model=sent,
            max_tokens=max_tokens,
            system=system,
            reasoning_effort=STRUCTURED_CALL_EFFORT,
            thinking=STRUCTURED_CALL_THINKING,
            pinned=True,
        )
        stop = _MCP_STOP_REASONS.get(response.stop_reason, response.stop_reason) or None
        # Priced as the cost log prices it: under the model sent, for the provider that served it
        cost = self._prices.cost(response.provider or SAMPLING_PROVIDER, sent, response.usage)
        # The model the API reports (a dated snapshot of an alias), else the one sent
        return SamplingReply(text=response.content, model=response.model or sent, stop_reason=stop, cost_usd=cost)


class MeteringUnavailableBackend(LLMBackend):
    """Stands in when sampling's metering could not be set up at startup (logged then, once):
    every request is refused with `reply` before anything is sent, since its spend could not be
    checked or priced."""

    def __init__(self, reply: str = SAMPLING_BUDGET_UNCHECKED) -> None:
        self._reply = reply

    async def complete(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        max_tokens: int = 1024,
        system: str | None = None,
    ) -> SamplingReply:
        raise SamplingRefusedError(self._reply)


def _to_llm_messages(messages: list[dict[str, Any]]) -> list[LLMMessage]:
    """MCP sampling messages as Pincer's. `content` is a string, one content block or a list of
    them; text blocks become the message text and image blocks its images."""
    return [_to_llm_message(m["role"], m.get("content", "")) for m in messages]


def _to_llm_message(role: str, content: Any) -> LLMMessage:
    blocks = content if isinstance(content, list) else [content]
    texts: list[str] = []
    images: list[ImageContent] = []
    for block in blocks:
        if isinstance(block, str):
            texts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            texts.append(str(block.get("text", "")))
        elif isinstance(block, dict) and block.get("type") == "image":
            if role != MessageRole.USER:
                raise SamplingRefusedError("[Sampling: images are only supported in user messages, request not sent]")
            if block.get("mimeType") not in _IMAGE_TYPES:
                raise SamplingRefusedError(
                    f"[Sampling: {block.get('mimeType')} images are not supported "
                    f"(use {', '.join(_IMAGE_TYPES[:-1])} or {_IMAGE_TYPES[-1]}), request not sent]"
                )
            images.append(ImageContent(data=str(block.get("data", "")), media_type=str(block.get("mimeType", ""))))
        else:
            # Audio has no Anthropic content block, and sampling sends no tools to use or answer
            kind = block.get("type") if isinstance(block, dict) else type(block).__name__
            raise SamplingRefusedError(f"[Sampling: {kind} content is not supported, request not sent]")
    return LLMMessage(role=MessageRole(role), content="".join(texts), images=images)


# ── Sampling handler ───────────────────────────────────────────────────────────


@dataclass
class _DailyBudgetTracker:
    """Simple in-memory daily spend tracker (resets at midnight UTC)."""

    budget: float
    _spend: float = field(default=0.0, init=False)
    _day: int = field(default=-1, init=False)

    def _today(self) -> int:
        return int(time.time() // 86400)

    def _maybe_reset(self) -> None:
        today = self._today()
        if today != self._day:
            self._spend = 0.0
            self._day = today

    def remaining(self) -> float:
        self._maybe_reset()
        return max(0.0, self.budget - self._spend)

    def record(self, cost: float) -> None:
        self._maybe_reset()
        self._spend += cost

    @property
    def exhausted(self) -> bool:
        return self.remaining() <= 0.0


class SamplingHandler:
    """
    Answers MCP sampling requests from connected servers via a pluggable LLMBackend.

    Sampling is opt-in: with `enabled=False` (default) every request is refused
    before the LLM is called.

    Features:
    - Daily budget enforcement: the backend's priced cost of each call, or a conservative
      estimate over the whole request and reply (chars / 4 × `cost_per_token`) when it has none
    - Per-request max_tokens cap
    - Refusals reported to the server as MCP errors, never as model output

    Args:
        llm_backend:     LLM backend to route requests to.
        enabled:         Whether to handle sampling requests (default False).
        budget_per_day:  Maximum USD spend per day (default 5.00).
        max_tokens:      Cap per-request token count (default 1024).
        cost_per_token:  Estimated USD per token, for backends that can't price a call (default 0.000003).
        default_model:   The model every request is sent to (`[mcp.server.sampling] model`).
    """

    def __init__(
        self,
        llm_backend: LLMBackend | None = None,
        enabled: bool = False,
        budget_per_day: float = 5.00,
        max_tokens: int = 1024,
        cost_per_token: float = 0.000003,  # ~$3/M tokens (Sonnet tier)
        default_model: str | None = None,
    ) -> None:
        self._backend = llm_backend
        self.enabled = enabled
        self._budget = _DailyBudgetTracker(budget=budget_per_day)
        self._max_tokens = max_tokens
        self._cost_per_token = cost_per_token
        self._default_model = default_model
        # Check, call and charge run one request at a time: concurrent requests that all passed the
        # check before any was charged would spend past the daily budget
        self._lock = asyncio.Lock()

    @property
    def answers(self) -> bool:
        """True when sampling is enabled and has a backend to answer with. Only then should a
        client advertise the sampling capability: otherwise every request would be refused."""
        return self.enabled and self._backend is not None

    async def sample(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        max_tokens: int | None = None,
        system: str | None = None,
    ) -> SamplingReply:
        """
        Run one sampling request through the backend, within the budget and the token cap.

        Args:
            messages:   List of {"role": ..., "content": ...} dicts, in MCP's wire form.
            model:      Model override; None sends the configured model.
            max_tokens: Tokens the caller asks for; capped at the configured maximum.
            system:     The system prompt, or None.

        Returns:
            The backend's reply.

        Raises:
            SamplingRefusedError: sampling is disabled, has no backend, or the budget is spent
                or can't be checked; nothing was sent. `reply` says why.
            SamplingFailedError: the backend failed on the request. `reply` is a fixed message;
                the error itself is only logged.
        """
        if not self.enabled:
            raise SamplingRefusedError("[Sampling disabled — set mcp.server.sampling.enabled = true to enable]")

        if self._backend is None:
            raise SamplingRefusedError("[Sampling: no LLM backend configured]")

        async with self._lock:
            return await self._sample_within_budget(self._backend, messages, model, max_tokens, system)

    async def _sample_within_budget(
        self,
        backend: LLMBackend,
        messages: list[dict[str, Any]],
        model: str | None,
        max_tokens: int | None,
        system: str | None,
    ) -> SamplingReply:
        """The budget check, the call and its charge; `sample` runs it under the lock."""
        if self._budget.exhausted:
            raise SamplingRefusedError(f"[Sampling budget exhausted — ${self._budget.budget:.2f}/day limit reached]")

        tokens = min(max_tokens or self._max_tokens, self._max_tokens)

        try:
            reply = await backend.complete(
                messages=messages,
                model=model or self._default_model,
                max_tokens=tokens,
                system=system,
            )
        except SamplingRefusedError as e:
            logger.info("Sampling request refused: %s", e.reply)
            raise
        except DailyBudgetReachedError as e:
            logger.info("Sampling request refused: the daily budget is reached")
            raise SamplingRefusedError("[Sampling: daily budget reached]") from e
        except BudgetCheckFailedError as e:
            logger.warning("Sampling request refused: the daily budget can't be checked", exc_info=True)
            raise SamplingRefusedError(SAMPLING_BUDGET_UNCHECKED) from e
        except Exception as e:
            logger.exception("Sampling request failed: %s", e)
            raise SamplingFailedError(SAMPLING_FAILED) from e

        cost = reply.cost_usd if reply.cost_usd is not None else self._estimate(messages, system, reply.text)
        self._budget.record(cost)
        logger.debug("Sampling: $%.5f (remaining budget: $%.4f)", cost, self._budget.remaining())
        return reply

    def _estimate(self, messages: list[dict[str, Any]], system: str | None, reply: str) -> float:
        """USD for a call the backend couldn't price: every character sent (images included, as
        their base64) and received, at chars / 4 ≈ tokens. It overcounts rather than letting a large
        prompt with a short reply slip past the budget."""
        chars = len(json.dumps(messages)) + len(system or "") + len(reply)
        return chars / 4 * self._cost_per_token

    async def create_message(
        self,
        context: ClientRequestContext,
        params: CreateMessageRequestParams,
    ) -> CreateMessageResult | ErrorData:
        """
        Answer a connected server's `sampling/createMessage` request (the MCP client's
        `sampling_callback`).

        The configured model answers: the server's model preferences are advisory and never
        override the operator's choice. A refusal goes back as an error, never as model text.

        Args:
            context: The SDK's request context (unused).
            params:  The server's request.

        Returns:
            The reply, or `ErrorData`: `INVALID_REQUEST` for a refused request (sampling off,
            budget, unsupported content, tools or stop sequences), `INTERNAL_ERROR` when the
            backend failed.
        """
        from mcp.types import INTERNAL_ERROR, INVALID_REQUEST, CreateMessageResult, ErrorData, TextContent

        # Pincer advertises sampling without tools, so a server sending them expects what it won't get
        if params.tools:
            return ErrorData(code=INVALID_REQUEST, message="[Sampling: tool use is not supported, request not sent]")
        # The providers take no stop sequences; answering without them would return text past the delimiter
        if params.stop_sequences:
            return ErrorData(
                code=INVALID_REQUEST, message="[Sampling: stop sequences are not supported, request not sent]"
            )
        # The wire form (`mimeType`, not `mime_type`) is what `_to_llm_message` reads
        messages = [m.model_dump(by_alias=True, exclude_none=True, mode="json") for m in params.messages]
        try:
            reply = await self.sample(messages, max_tokens=params.max_tokens, system=params.system_prompt)
        except SamplingFailedError as e:
            return ErrorData(code=INTERNAL_ERROR, message=e.reply)
        except SamplingRefusedError as e:
            return ErrorData(code=INVALID_REQUEST, message=e.reply)
        return CreateMessageResult(
            role="assistant",
            content=TextContent(type="text", text=reply.text),
            model=reply.model or self._default_model or "unknown",
            stop_reason=reply.stop_reason,
        )

    @property
    def budget_remaining(self) -> float:
        """Remaining daily budget in USD."""
        return self._budget.remaining()

    @property
    def is_exhausted(self) -> bool:
        """True if the daily budget is spent."""
        return self._budget.exhausted
