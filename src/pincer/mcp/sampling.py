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
    from collections.abc import Callable

    from mcp.client.session import ClientRequestContext
    from mcp.types import CreateMessageRequestParams, CreateMessageResult, ErrorData

    from pincer.config import Settings
    from pincer.config.pricing import PriceTable
    from pincer.llm.base import BaseLLMProvider, LLMResponse
    from pincer.llm.cost_tracker import CostTracker
    from pincer.mcp.config import MCPConfig, MCPSamplingConfig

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
# A reasoning model that can't switch reasoning off can spend the whole limit on it
SAMPLING_NO_TEXT = "[Sampling error: max_tokens ({tokens}) was used up before any text was written]"
# How long shutdown waits for requests already sent, so that their cost is recorded
_DRAIN_SECONDS = 5.0

# The LLM APIs' stop reasons (Anthropic's, and OpenAI's "stop") as MCP names them; one MCP has no
# name for passes through as is
_MCP_STOP_REASONS = {
    "end_turn": "endTurn",
    "max_tokens": "maxTokens",
    "stop_sequence": "stopSequence",
    "stop": "endTurn",
}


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

    Implementors: AgentLLMBackend (inside the agent) and StandaloneLLMBackend (`pincer mcp serve`).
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


def agent_sampling_model(settings: Settings, model: str) -> str:
    """The model the agent's default provider is asked for when it samples.

    Args:
        settings: The agent's settings.
        model:    The model asked for; "" when `[mcp.server.sampling]` names none.

    Returns:
        `model`, or the provider's own default model where `model` can't be sent: a `claude-*` id on
        an OpenAI-wire provider, as for the summarizer, or no model on any provider but `anthropic`
        (a compatible endpoint may serve no Claude model). On `anthropic`, no model means
        `DEFAULT_SAMPLING_MODEL`.
    """
    from pincer.llm.router import provider_default_model, wire_safe_model
    from pincer.mcp.config import DEFAULT_SAMPLING_MODEL

    name = settings.default_provider
    if not model and name == SAMPLING_PROVIDER:
        return DEFAULT_SAMPLING_MODEL
    return wire_safe_model(settings, name, model) or provider_default_model(settings, name)


def _instead_of_unpriced(model: str, default: str) -> str:
    """`default`, sent because `model` has no price."""
    logger.info("MCP sampling: no [pricing] entry for the requested model %r; using %r", model, default)
    return default


async def _pinned_reply(
    llm: BaseLLMProvider,
    messages: list[dict[str, Any]],
    model: str,
    max_tokens: int,
    system: str | None,
    cost: Callable[[LLMResponse], float | None],
) -> SamplingReply:
    """One sampling request, with the pinned effort and thinking of Pincer's internal calls."""
    response = await llm.complete(
        _to_llm_messages(messages),
        model=model,
        max_tokens=max_tokens,
        system=system,
        reasoning_effort=STRUCTURED_CALL_EFFORT,
        thinking=STRUCTURED_CALL_THINKING,
        pinned=True,
    )
    return SamplingReply(
        text=response.content,
        # The model the API reports (a dated snapshot of an alias), else the one sent
        model=response.model or response.request_model or model,
        stop_reason=_MCP_STOP_REASONS.get(response.stop_reason, response.stop_reason) or None,
        cost_usd=cost(response),
    )


class AgentLLMBackend(LLMBackend):
    """
    LLM backend that uses the running agent's LLM router (`pincer run`, the embedded shell).

    Requests go to the default provider, with the agent's failover. Each one passes the daily
    budget check first and is recorded in the agent's cost log after (`MeteredLLM`); like the
    agent's other internal calls it pins its own effort and thinking, not the operator's.

    Args:
        llm:      The agent's LLM; the agent owns it and closes it.
        costs:    The agent's initialized cost tracker, with its price table; the agent owns it and closes it.
        settings: The settings the router was built from.
        model:    The configured sampling model; "" when none is set (see `agent_sampling_model`).
    """

    def __init__(self, llm: BaseLLMProvider, costs: CostTracker, settings: Settings, model: str) -> None:
        from pincer.llm.cost_tracker import MeteredLLM

        self._llm = MeteredLLM(llm, costs, settings.default_provider)
        self._settings = settings
        self._prices = costs.prices
        self.default_model = agent_sampling_model(settings, model)

    def can_price(self, model: str) -> bool:
        """Whether the default provider's calls to a model can be counted against the budgets.

        Args:
            model: The model name that would be sent.

        Returns:
            True when the model has a `[pricing]` entry, or the default provider is free.
        """
        from pincer.llm.router import is_free_provider

        return model in self._prices or is_free_provider(self._settings, self._settings.default_provider)

    async def complete(
        self,
        messages: list[dict[str, Any]],
        model: str | None = None,
        max_tokens: int = 1024,
        system: str | None = None,
    ) -> SamplingReply:
        sent = agent_sampling_model(self._settings, model) if model else self.default_model
        if not self.can_price(sent):
            sent = _instead_of_unpriced(sent, self.default_model)
        return await _pinned_reply(self._llm, messages, sent, max_tokens, system, self._cost)

    def _cost(self, response: LLMResponse) -> float | None:
        """What the cost log recorded: priced for the provider and model that answered, which after a
        failover are not the ones asked. None when that model has no price: the reply is billed already,
        so the handler estimates its cost instead of losing it."""
        from pincer.config.pricing import UnpricedModelError
        from pincer.llm.router import is_free_provider

        provider = response.provider or self._settings.default_provider
        if is_free_provider(self._settings, provider):
            return 0.0
        try:
            return self._prices.cost(provider, response.request_model or response.model, response.usage)
        except UnpricedModelError:
            return None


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
            sent = _instead_of_unpriced(sent, self._default_model)

        def cost(response: LLMResponse) -> float:
            # Priced as the cost log prices it: under the model sent, for the provider that served it
            return self._prices.cost(response.provider or SAMPLING_PROVIDER, sent, response.usage)

        return await _pinned_reply(self._llm, messages, sent, max_tokens, system, cost)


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
        self._sent: set[asyncio.Task[SamplingReply]] = set()  # each holds the lock until it is charged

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
            SamplingFailedError: the backend failed on the request (`reply` is a fixed message; the
                error itself is only logged), or the reply hit the token limit with no text.
        """
        if not self.enabled:
            raise SamplingRefusedError("[Sampling disabled — set mcp.server.sampling.enabled = true to enable]")

        if self._backend is None:
            raise SamplingRefusedError("[Sampling: no LLM backend configured]")

        # A server can drop its request (or its tool call times out) while the LLM answers, which cancels
        # this coroutine. The provider bills the call all the same, so it runs on and is charged.
        await self._lock.acquire()
        task = asyncio.create_task(self._sample_within_budget(self._backend, messages, model, max_tokens, system))
        self._sent.add(task)
        task.add_done_callback(self._finished)
        return await asyncio.shield(task)

    def _finished(self, task: asyncio.Task[SamplingReply]) -> None:
        self._sent.discard(task)
        self._lock.release()
        if not task.cancelled():
            task.exception()  # logged already; read here so asyncio doesn't report it when nobody waits

    async def drain(self, timeout: float = _DRAIN_SECONDS) -> None:
        """Let requests already sent finish and be charged, before the LLM and the cost log close.

        Args:
            timeout: Seconds to wait; a request still running then is cancelled and not charged.
        """
        if not self._sent:
            return
        _, running = await asyncio.wait(self._sent, timeout=timeout)
        if running:
            logger.warning("MCP sampling: a request was still running at shutdown; its cost is not recorded")
            for task in running:
                task.cancel()
            await asyncio.wait(running)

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
        if not reply.text and reply.stop_reason == "maxTokens":
            raise SamplingFailedError(SAMPLING_NO_TEXT.format(tokens=tokens))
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


# ── Wiring ─────────────────────────────────────────────────────────────────────


def enabled_sampling(config: MCPConfig) -> MCPSamplingConfig | None:
    """The `[mcp.server.sampling]` settings, when sampling is on.

    Args:
        config: The MCP configuration.

    Returns:
        The settings, or None when sampling is off or not configured.
    """
    sampling = getattr(getattr(config, "server", None), "sampling", None)
    return sampling if sampling is not None and sampling.enabled else None


def refuse_unpriced(model: str) -> MeteringUnavailableBackend:
    """Stand in for a backend whose model has no price, logging that once.

    Args:
        model: The sampling model with no `[pricing]` entry.

    Returns:
        A backend that refuses every request, naming the model.
    """
    logger.error(
        "MCP sampling: no [pricing] entry for the sampling model %r; every sampling request will be refused", model
    )
    return MeteringUnavailableBackend(SAMPLING_MODEL_UNPRICED.format(model=model))


def build_agent_backend(
    config: MCPConfig, llm: BaseLLMProvider, costs: CostTracker, settings: Settings
) -> LLMBackend | None:
    """Build the sampling backend that uses the running agent's LLM.

    Args:
        config:   The MCP configuration.
        llm:      The agent's LLM.
        costs:    The agent's initialized cost tracker.
        settings: The agent's settings.

    Returns:
        The backend; None when sampling is off; one that refuses every request when the model it
        would use has no price.
    """
    sampling = enabled_sampling(config)
    if sampling is None:
        return None
    backend = AgentLLMBackend(llm, costs, settings, str(sampling.model))
    if not backend.can_price(backend.default_model):
        return refuse_unpriced(backend.default_model)
    return backend


def build_sampling_handler(config: MCPConfig, backend: LLMBackend | None) -> SamplingHandler:
    """Build the handler `[mcp.server.sampling]` describes.

    Args:
        config:  The MCP configuration.
        backend: What answers the requests; None when there is no LLM to answer with.

    Returns:
        The handler, disabled when sampling is off.
    """
    sampling = enabled_sampling(config)
    if sampling is None:
        return SamplingHandler(enabled=False)
    return SamplingHandler(
        llm_backend=backend,
        enabled=True,
        budget_per_day=sampling.budget_per_day,
        max_tokens=sampling.max_tokens,
        default_model=sampling.model or None,
    )


def client_sampling_handler(config: MCPConfig, handler: SamplingHandler) -> SamplingHandler | None:
    """Decide what the client manager answers sampling requests with, warning when sampling is
    enabled but no server will get an answer.

    Args:
        config:  The MCP configuration.
        handler: The handler built from it.

    Returns:
        `handler`, or None when it can't answer, so that the capability isn't advertised.
    """
    if not handler.answers:
        if handler.enabled:
            logger.warning("MCP sampling is enabled but has no LLM backend here; connected servers can't sample")
        return None
    if not any(s.enabled and s.sampling for s in config.servers):
        logger.warning("MCP sampling is enabled but no [[mcp.servers]] entry sets sampling = true")
    return handler
