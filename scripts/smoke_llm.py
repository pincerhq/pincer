#!/usr/bin/env python3
"""Answer one question: do the configured LLM models accept the requests we send?

Unit tests mock the SDKs, so they cannot tell when a model starts rejecting a
request param (a 400 on `temperature`, `max_tokens`, …) or stops returning tool
calls. This sends the same three request shapes the app does — `complete`, a
streamed turn (`stream_turn`), and a tool round-trip ending in `stream_turn` —
through the real providers and reports each one.

Then, on the voice turn model (issue #345): effort `low`, thinking `disabled`, a
tool loop that sends the thinking back, a tampered signature and an edited
history (both must get a 400), a model switch mid-loop (with --switch-model), a
continuation after the tool list changed (the API drops the thinking that no longer
fits), prompt-cache reads across two turns, and a forced max_tokens cut-off. On each
--openai-model: reasoning_effort `low`, thinking `disabled`, `xhigh`, and `minimal` sent past Pincer's table (5.2+); a
model the table doesn't know must be sent without any reasoning_effort.

Then, on Anthropic direct only (sdk-upgrade-deferred-tools, slice 2), `--deferred-probe --out-dir DIR`: are tool
definitions declared with `defer_loading` left out of the bill, and does surfacing a tool through a `tool_addition`
system message leave the prompt cache and the earlier thinking intact? Eight free token counts first (the block
shapes, both beta headers), then five paid requests: a deferred conversation of three requests and a control that
edits tools[] instead, which must show a cache write or a dropped thinking block or the run is void.
`--count-only` stops after the free counts.

These are real, paid API calls. --dry-run prints every request first (model,
max_tokens, the effort and thinking sent) and sends nothing; a run above
MAX_LIVE_REQUESTS is refused.

Usage:
    # what a run would send, without sending it
    uv run python scripts/smoke_llm.py --dry-run

    # the models configured in .env (default, summary, voice turn model, and failover providers)
    uv run python scripts/smoke_llm.py

    # specific models, as provider:model; one check
    uv run python scripts/smoke_llm.py --model anthropic:claude-haiku-5-5 --model openai:gpt-5-mini
    uv run python scripts/smoke_llm.py --check signature-tamper --switch-model azure:claude-sonnet-5-5

    # the OpenAI-wire checks, on the OpenAI-compatible slot
    uv run python scripts/smoke_llm.py --check openai-effort-low --openai-model azure-openai:gpt-5.4-mini

    # the deferred-tools probe: the plan, the free counts, then the paid run (about $0.20)
    uv run python scripts/smoke_llm.py --deferred-probe --dry-run
    uv run python scripts/smoke_llm.py --deferred-probe --count-only --out-dir /abs/scratch/dir
    uv run python scripts/smoke_llm.py --deferred-probe --out-dir /abs/scratch/dir

Prints one PASS / FAIL / SKIP line per check, never a key, a base URL or any
thinking. Exit 0 when nothing failed, 1 otherwise, 2 when refused.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import anthropic

from pincer.config import Settings
from pincer.config.pricing import PriceTable, TokenUsage, load_price_table
from pincer.exceptions import LLMError
from pincer.llm.anthropic_common import (
    AnthropicCompatibleProvider,
    _input_transformations,
    _thinking_dropped,
    _usage_counts,
)
from pincer.llm.base import (
    STOP_REASON_MAX_TOKENS,
    BaseLLMProvider,
    LLMMessage,
    LLMResponse,
    MessageRole,
    ToolCall,
    rate_limit_retries,
)
from pincer.llm.capabilities import BINDING_BETA, anthropic_error_field, endpoint_capabilities, reasoning_wire
from pincer.llm.model_params import DropReason, ReasoningParams, ReasoningWire, resolve_reasoning, thinking_is_bound
from pincer.llm.openai_common import OpenAICompatibleProvider
from pincer.llm.replay import wire_tag
from pincer.llm.router import (
    is_openai_wire,
    provider_default_model,
    summary_target,
    voice_turn_target,
    wire_safe_model,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from openai.types.shared import ReasoningEffort as OpenAIReasoningEffort

    from pincer.config.llm import ReasoningEffort, ThinkingMode

# Matches the voice default (PINCER_VOICE_MAX_RESPONSE_TOKENS=1024): a model that
# spends it before answering fails here as on a call. A ceiling, not a cost.
MAX_TOKENS = 1024
# Every voice check runs at the voice default limit, except the forced cut-off.
VOICE_MAX_TOKENS = 1024
CUTOFF_MAX_TOKENS = 32
# Shortest configured key that `redact` hides; real keys are far longer.
_MIN_REDACTED_KEY_LENGTH = 8
# Cost bound: a run that would send more requests than this is refused (exit 2), nothing sent.
MAX_LIVE_REQUESTS = 40
# The OpenAI-wire checks: small, as reasoning and text share it (max_completion_tokens).
OPENAI_MAX_TOKENS = 512

# ── Cost baseline (sdk-upgrade-deferred-tools, slice 1) ──
# The model, ceilings and conversation of `--cost-baseline`. The same script is run again after the change.
BASELINE_MODEL = "claude-sonnet-5-5"
# Hard stops of a live baseline: priced spend, and requests beyond the planned ones (a model that loops on tools)
BASELINE_MAX_COST_USD = 0.75
BASELINE_SLACK_REQUESTS = 3
# A ceiling on one reply, not a cost: tight enough to bound spend, loose enough that adaptive thinking
# never ends in a truncation refusal. Not part of the cached prefix.
BASELINE_MAX_TOKENS = 16000
BASELINE_USER = "baseline-user"
BASELINE_CHANNEL = "baseline"
# The five user turns (text, tool-name prefix the turn is expected to call). Turn 3 changes topic to
# something only a different tool can answer; nothing else is judged.
BASELINE_TURNS: tuple[tuple[str, str | None], ...] = (
    ("I'm planning a weekend trip to Lviv. Name three things worth seeing, in two sentences.", None),
    ("We like old architecture and coffee. Which of your three suits that best? One sentence.", None),
    ("Different topic: what is the weather in Kyiv right now?", "openweathermap__"),
    ("And is that warm for this time of year? One sentence.", None),
    ("Thanks. Sum up this whole conversation in one sentence.", None),
)
# What a stubbed tool call returns, by name prefix; no tool is ever really executed in a baseline.
BASELINE_CANNED_RESULTS = {
    "openweathermap__": json.dumps({"city": "Kyiv", "temp_c": 4, "conditions": "light rain", "wind_ms": 3}),
}
# The free token counts a baseline takes of request 1 (`count_split` takes them in this order)
BASELINE_COUNT_LABELS = (
    "message-alone",
    "tools-as-sent",
    "tools-without-nonce",
    "system-prompt",
    "tools-and-system-prompt",
    "one-trivial-tool",
    "always-included-tools",
)
BASELINE_COUNT_CALLS = len(BASELINE_COUNT_LABELS)
# The smallest tool the API accepts: counting it measures the fixed overhead of declaring any tool
BASELINE_FLOOR_TOOL = {
    "name": "noop",
    "description": "Do nothing.",
    "input_schema": {"type": "object", "properties": {}},
}
BASELINE_DEFAULT_RESULT = json.dumps({"note": "stubbed by the cost baseline; no tool was executed"})

# ── Deferred-tools probe (sdk-upgrade-deferred-tools, slice 2) ──
# The beta that takes `defer_loading` tools and `tool_addition` blocks (by reference or by value), and the older
# by-reference one; the probe sends the first and only asks the free token counter about the second.
PROBE_BETA = "inline-tools-2026-09-15"
PROBE_BETA_OLD = "mid-conversation-tool-changes-2026-07-01"
# Hard stops of a live probe: priced spend, and requests beyond the planned ones
PROBE_MAX_COST_USD = 0.40
PROBE_SLACK_REQUESTS = 2
# A ceiling on one reply, not a cost and not in the cached prefix; a reply that hits it voids the run
PROBE_MAX_TOKENS = 8000
PROBE_USER = "probe-user"
# The tool the second turn needs: it is non-core, so it is deferred and the second turn surfaces it
PROBE_ADDED_PREFIX = "openweathermap__"
# Turn one has to make the model think (a thinking block must exist to be kept or dropped) and call no tool
PROBE_TURN1 = (
    "Plan a day in Lviv with three stops. A opens at 9. B closes at 12. C is open 11 to 15. Walking: A to B 20 "
    "minutes, B to C 40, A to C 15. Think it through step by step before you answer: check every order against "
    "the opening hours, then give the best one with arrival times in three short lines. No tools are needed."
)
# Every paid request asks for this effort, on B and on the control alike. A deliberate deviation from the
# deployment's own setting (medium skipped thinking on turn one in the first paid run): what is under test, the
# cache and the thinking blocks across a tool addition, does not depend on how hard the model thinks.
PROBE_EFFORT = "high"
PROBE_TURN2 = "Different topic: what is the weather in Kyiv right now?"
PROBE_CANNED_RESULT = json.dumps({"city": "Kyiv", "temp_c": 4, "conditions": "light rain", "wind_ms": 3})
# A stand-in for turn one's reply in the free counts of a turn-two body (the real reply does not exist yet)
PROBE_STUB_REPLY = "A at 9:00, then C at 11:00, then B is closed; so A, B at 9:20, C at 11:00."
# A tool no request declares: an addition naming it must be refused (the free shape check's own control)
PROBE_UNDECLARED_TOOL = "probe__never_declared"
# The labels of the five paid requests (B: deferred, one conversation; C: the control) and the nine free counts
PROBE_PAID_LABELS = ("b1", "b2", "b3", "c1", "c2")
PROBE_COUNT_LABELS = (
    "a",
    "b",
    "core-only",
    "b-turn2-plain",
    "b-turn2-addition",
    "b-turn2-addition-old-header",
    "b-turn2-undeclared",
    "b-no-beta",
    "b-reordered",
)
# B1 ends the run when its billed prompt is at least this share of the all-tools count: deferral saved nothing
PROBE_NO_SAVING_SHARE = 0.9
# The billing check passes when B1 saved at least this share of the tokens the deferred definitions add
PROBE_SAVED_MIN = 0.8
# A request reads the previous prefix when it reads at least the previous prompt minus this (rounding of the
# uncached tail)
PROBE_READ_SLACK = 64
# Turn three adds a tool result and a reply: more than this written means its prefix was not read
PROBE_B3_WRITE_CEILING = 1500
# Slice 1's billed request 1 on the same registry (all tools, whole-registry system prompt): count(A) is shown
# next to it, and flagged when the two differ by more than PROBE_BASELINE_TOLERANCE
PROBE_BASELINE_PROMPT = 51_858
PROBE_BASELINE_TOLERANCE = 0.01

Status = Literal["PASS", "FAIL", "SKIP"]
BuildFn = Callable[[Settings, str, str], BaseLLMProvider]
# A 400 proves a check only when the same request shape, untouched, was accepted.
CONTROLS = {"signature-tamper": "tool-loop-thinking", "edited-history": "tool-loop-thinking"}
# Invites thinking before the tool call: the checks that send thinking back need some.
LOOP_PROMPT = "Kyiv or Lviv: think about which city's weather matters for a trip today, then call get_weather for Kyiv."
CUTOFF_PROMPT = "Write 300 words about the history of Kyiv's weather, then call get_weather for Kyiv."

WEATHER_TOOL = [
    {
        "name": "get_weather",
        "description": "Get the current weather for a city.",
        "input_schema": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
    }
]

# The cache check's tools: Pincer's only cache breakpoint is on the last tool, so the tools
# block is the cached prefix. ~1,500 tokens, safely above Haiku 5.5's 512-token minimum
# cacheable prompt (down from 4,096 on Haiku 4.5), at a few thousand input tokens per run.
_CITY_FACTS = " ".join(
    f"City {i}: population band {i % 7}, rainfall band {i % 5}, typical spring high {10 + i % 15}C, "
    f"winter low {-12 + i % 9}C, river or coast: {'yes' if i % 2 else 'no'}."
    for i in range(1, 51)
)
CACHE_TOOLS = [
    *WEATHER_TOOL,
    {
        "name": "lookup_city_facts",
        "description": f"Look up stored facts about a city. Reference table: {_CITY_FACTS}",
        "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    },
]
# Rough size of that prefix (chars / 4), printed by --dry-run.
CACHE_PREFIX_TOKENS = len(json.dumps(CACHE_TOOLS)) // 4


def _provider_model(settings: Settings, name: str) -> str:
    """The model a provider is built with: its own `*_model`, else `default_model`."""
    if name == "anthropic":
        own = settings.anthropic_model
    elif name == "openai":
        own = settings.openai_model
    elif name == settings.openai_compatible_provider:
        own = settings.openai_compatible_model
    elif name == settings.anthropic_compatible_provider:
        own = settings.anthropic_compatible_model
    else:
        own = ""
    return str(own or settings.default_model)


def default_targets(settings: Settings) -> list[tuple[str, str]]:
    """(provider, model) pairs the app would call with this configuration."""
    keys = {
        "anthropic": settings.anthropic_api_key.get_secret_value(),
        "openai": settings.openai_api_key.get_secret_value(),
    }
    known = {*keys, settings.openai_compatible_provider, settings.anthropic_compatible_provider}
    targets: list[tuple[str, str]] = []

    def add(provider: str, model: str) -> None:
        # A well-known provider without a key cannot be built; leave it out
        # rather than report a setup failure for something the app never calls.
        if not provider or not model or keys.get(provider, "set") == "":
            return
        if (provider, model) not in targets:
            targets.append((provider, model))

    # The router's pool: the primary, then the failovers.
    for name in [settings.default_provider, *settings.fallback_providers]:
        add(name, _provider_model(settings, name))
    # Built on demand (voice turn model) when they have a key and their own model.
    if settings.anthropic_model:
        add("anthropic", settings.anthropic_model)
    if settings.openai_model:
        add("openai", settings.openai_model)
    # Same resolution as LLMRouter.get_summarizer().
    summary_provider, summary_model = summary_target(settings)
    if summary_model.startswith("claude") and is_openai_wire(settings, summary_provider):
        summary_model = ""
    add(summary_provider, summary_model or _provider_model(settings, summary_provider))
    # "provider:model" names both; a bare model runs on the default provider.
    turn_provider, sep, turn_model = settings.voice_turn_model.partition(":")
    if sep:
        # An unknown provider name falls back to the default provider and model.
        if turn_provider.strip() in known:
            add(turn_provider.strip(), turn_model.strip())
    else:
        add(settings.default_provider, settings.voice_turn_model.strip())
    return targets


def make_provider(settings: Settings, provider: str, model: str) -> BaseLLMProvider:
    """Build the provider with `model` as its own model, so a model passed on
    the command line works even when that provider has none configured."""
    if provider == "anthropic":
        return AnthropicCompatibleProvider(settings.model_copy(update={"anthropic_model": model}), provider)
    if provider == settings.anthropic_compatible_provider:
        return AnthropicCompatibleProvider(settings.model_copy(update={"anthropic_compatible_model": model}), provider)
    field = "openai_model" if provider == "openai" else "openai_compatible_model"
    return OpenAICompatibleProvider(settings.model_copy(update={field: model}), provider)


async def check_complete(provider: BaseLLMProvider, model: str) -> str:
    messages = [LLMMessage(role=MessageRole.USER, content="Reply with the single word: pong")]
    response = await provider.complete(messages, model=model, temperature=0, max_tokens=MAX_TOKENS)
    if not response.content.strip():
        raise AssertionError(f"empty reply (stop_reason={response.stop_reason}, out={response.output_tokens})")
    return f"{response.content.strip()[:40]!r} ({response.output_tokens} tokens out)"


async def check_stream(provider: BaseLLMProvider, model: str) -> str:
    messages = [LLMMessage(role=MessageRole.USER, content="Reply with the single word: pong")]
    chunks = [
        e.text
        async for e in provider.stream_turn(messages, model=model, temperature=0, max_tokens=MAX_TOKENS)
        if e.text
    ]
    text = "".join(chunks).strip()
    if not text:
        raise AssertionError("stream produced no text")
    return f"{text[:40]!r} ({len(chunks)} chunks)"


async def check_tool_round_trip(provider: BaseLLMProvider, model: str) -> str:
    messages = [LLMMessage(role=MessageRole.USER, content="What's the weather in Kyiv? Use the tool.")]
    first = await provider.complete(messages, tools=WEATHER_TOOL, model=model, temperature=0, max_tokens=MAX_TOKENS)
    if not first.tool_calls:
        raise AssertionError(f"no tool call (stop_reason={first.stop_reason}, content={first.content[:60]!r})")

    messages.append(LLMMessage(role=MessageRole.ASSISTANT, content=first.content, tool_calls=first.tool_calls))
    for call in first.tool_calls:
        messages.append(LLMMessage(role=MessageRole.TOOL_RESULT, content="12C, light rain", tool_call_id=call.id))

    final = None
    async for event in provider.stream_turn(
        messages, tools=WEATHER_TOOL, model=model, temperature=0, max_tokens=MAX_TOKENS
    ):
        if event.response is not None:
            final = event.response
    if final is None or not final.content.strip():
        stop = final.stop_reason if final else "no final event"
        raise AssertionError(f"no answer after the tool result ({stop})")
    return f"{first.tool_calls[0].name}({first.tool_calls[0].arguments}) -> {final.content.strip()[:50]!r}"


CHECKS = (
    ("complete", check_complete),
    ("stream", check_stream),
    ("tool round-trip", check_tool_round_trip),
)


# ── Voice-target checks (issue #345) ─────────────────────


@dataclass(frozen=True)
class Outcome:
    status: Status
    detail: str


@dataclass
class VoiceTarget:
    """What the voice checks run on: the configured voice turn model."""

    name: str
    model: str
    provider: BaseLLMProvider
    switch: tuple[str, str, BaseLLMProvider] | None = None  # --switch-model, built


@dataclass(frozen=True)
class PlannedRequest:
    """One request a run would send, as `--dry-run` prints it (effort and thinking as sent)."""

    target: str
    check: str
    model: str
    max_tokens: int
    effort: str
    thinking: str
    replays_thinking: bool
    kind: str = "messages"  # "count_tokens" for the free token counts of the cost baseline


# The check a request belongs to, for the dry-run list
_current_check: ContextVar[str] = ContextVar("smoke_check", default="")


class DryRunProvider(BaseLLMProvider):  # type: ignore[misc]  # plain mypy can't resolve pincer from scripts/
    """Sends nothing: records each request and answers with a signed thinking block, a tool
    call (when tools are offered) and text, so every check walks its whole path."""

    def __init__(self, settings: Settings, name: str, planned: list[PlannedRequest]) -> None:
        self._settings = settings
        self._name = name
        self._planned = planned
        self._wire = reasoning_wire(settings, name) or ReasoningWire.ANTHROPIC

    def _record(
        self,
        messages: list[LLMMessage],
        tools: list[dict[str, Any]] | None,
        model: str | None,
        max_tokens: int | None,
        effort: ReasoningEffort | None,
        thinking: ThinkingMode | None,
    ) -> LLMResponse:
        model = model or provider_default_model(self._settings, self._name)
        max_tokens = max_tokens or self._settings.max_tokens
        params = resolve_reasoning(
            self._wire,
            model,
            self._settings.reasoning_effort if effort is None else effort,
            self._settings.thinking if thinking is None else thinking,
            with_tools=bool(tools),
        )
        sent_effort = params.fragment.get("output_config", {}).get("effort") or params.fragment.get("reasoning_effort")
        sent_thinking = params.fragment.get("thinking", {}).get("type", "-")
        if (
            self._wire is ReasoningWire.ANTHROPIC
            and endpoint_capabilities(self._settings, self._name).drop_block
            and thinking_is_bound(model, params)
        ):
            sent_thinking = "adaptive"  # the binding controls ride on adaptive thinking (issue #358)
        self._add(
            model,
            max_tokens,
            _with_dropped(sent_effort or "-", params, "reasoning_effort"),
            _with_dropped(sent_thinking, params, "thinking"),
            any(_carries_thinking(m) for m in messages),
        )
        return LLMResponse(
            content="pong",
            tool_calls=[ToolCall(id="dry_1", name="get_weather", arguments={"city": "Kyiv"})] if tools else [],
            model=model,
            provider=self._name,
            stop_reason=STOP_REASON_MAX_TOKENS if max_tokens <= CUTOFF_MAX_TOKENS else "end_turn",
            raw=[{"type": "thinking", "thinking": "", "signature": "ZHJ5LXJ1bg=="}],
            wire=wire_tag(self._name, model),
        )

    def _add(self, model: str, max_tokens: int, effort: str, thinking: str, replays: bool) -> None:
        self._planned.append(
            PlannedRequest(f"{self._name}:{model}", _current_check.get(), model, max_tokens, effort, thinking, replays)
        )

    def record_raw(self, model: str, effort: OpenAIReasoningEffort) -> None:
        """A request sent past the resolver (`_send_raw_effort`)."""
        self._add(model, OPENAI_MAX_TOKENS, effort or "-", "-", False)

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
    ) -> LLMResponse:
        return self._record(messages, tools, model, max_tokens, reasoning_effort, thinking)

    async def close(self) -> None:
        return None


def _with_dropped(sent: str, params: ReasoningParams, setting: str) -> str:
    """What went out for `setting`, or why nothing did: e.g. `low`, `-`, `dropped(unrecognised model)`."""
    dropped = [str(d.reason) for d in params.dropped if d.setting == setting]
    return f"dropped({'; '.join(dropped)})" if dropped else sent


def voice_target(settings: Settings) -> tuple[str, str]:
    """(provider, model) a voice turn asks for, resolved without building anything, so a
    provider that can't be built fails here instead of silently falling back to the default."""
    name, model = voice_turn_target(settings)
    return name, wire_safe_model(settings, name, model) or provider_default_model(settings, name)


async def _turn(
    provider: BaseLLMProvider,
    model: str,
    messages: list[LLMMessage],
    *,
    tools: list[dict[str, Any]] | None = None,
    max_tokens: int = VOICE_MAX_TOKENS,
    effort: ReasoningEffort = "",
    thinking: ThinkingMode = "",
) -> LLMResponse:
    """One voice-style request (`stream_turn`), with effort and thinking given explicitly
    ("" sends nothing) so the owner's global settings never change what is checked."""
    final = None
    async for event in provider.stream_turn(
        messages, tools=tools, model=model, max_tokens=max_tokens, reasoning_effort=effort, thinking=thinking
    ):
        if event.response is not None:
            final = event.response
    if final is None:
        raise AssertionError("no final event")
    return final


def _pong() -> list[LLMMessage]:
    return [LLMMessage(role=MessageRole.USER, content="Reply with the single word: pong")]


def _not_sent(params: ReasoningParams) -> str:
    return ", ".join(f"{d.setting}={d.value} dropped ({d.reason})" for d in params.dropped) or "nothing to send"


async def check_effort_low(t: VoiceTarget) -> Outcome:
    params = resolve_reasoning(ReasoningWire.ANTHROPIC, t.model, "low", "")
    if "output_config" not in params.fragment:
        return Outcome("FAIL", f"effort low is not sent to {t.model}: {_not_sent(params)}")
    reply = await _turn(t.provider, t.model, _pong(), effort="low")
    if not reply.content.strip():
        return Outcome("FAIL", f"empty reply (stop_reason={reply.stop_reason}, out={reply.output_tokens})")
    return Outcome("PASS", f"{reply.content.strip()[:40]!r} ({reply.output_tokens} tokens out)")


def _carries_thinking(message: LLMMessage) -> bool:
    return any(block["type"] in ("thinking", "redacted_thinking") for block in message.raw)


def _thinking_blocks(reply: LLMResponse) -> list[dict[str, Any]]:
    """The thinking blocks of a reply's raw output, in order."""
    return [b for b in reply.raw if b["type"] in ("thinking", "redacted_thinking")]


def _thinking_summary(blocks: list[dict[str, Any]]) -> str:
    """How many thinking blocks came back and whether each is signed — never their content."""
    marks = [
        "redacted" if b["type"] == "redacted_thinking" else "signed" if b.get("signature") else "UNSIGNED"
        for b in blocks
    ]
    return f"{len(blocks)} thinking block(s) returned ({', '.join(marks) or 'none'})"


async def check_thinking_disabled(t: VoiceTarget) -> Outcome:
    params = resolve_reasoning(ReasoningWire.ANTHROPIC, t.model, "", "disabled")
    if any(d.setting == "thinking" for d in params.dropped):
        # Unlike a dropped effort (FAIL): some models can't turn thinking off at all (Opus 5.5)
        return Outcome("SKIP", f"disabled not supported by {t.model}; nothing to check")
    if "thinking" not in params.fragment:
        return Outcome("SKIP", f"{t.model} does not think by default; nothing to check")
    reply = await _turn(t.provider, t.model, _pong(), thinking="disabled")
    if _thinking_blocks(reply):
        return Outcome("FAIL", _thinking_summary(_thinking_blocks(reply)))
    if not reply.content.strip():
        return Outcome("FAIL", f"empty reply (stop_reason={reply.stop_reason}, out={reply.output_tokens})")
    return Outcome("PASS", f"{reply.content.strip()[:40]!r}, no thinking returned")


async def _tool_step(
    t: VoiceTarget, tools: list[dict[str, Any]] = WEATHER_TOOL
) -> tuple[list[LLMMessage], LLMResponse]:
    """Step 1 of a tool loop, as the voice turn sends it (no effort or thinking set: the
    model's default), and the history step 2 sends: the response with its thinking, then
    the tool results. Raises when there is no tool call or no thinking to send back."""
    messages = [LLMMessage(role=MessageRole.USER, content=LOOP_PROMPT)]
    first = await _turn(t.provider, t.model, messages, tools=tools)
    if not first.tool_calls:
        raise AssertionError(f"no tool call (stop_reason={first.stop_reason})")
    if not _thinking_blocks(first):
        raise AssertionError(f"no thinking returned; replay unproven (stop_reason={first.stop_reason})")
    messages.append(LLMMessage.from_response(first))
    for call in first.tool_calls:
        messages.append(LLMMessage(role=MessageRole.TOOL_RESULT, content="12C, light rain", tool_call_id=call.id))
    return messages, first


def _answered(reply: LLMResponse) -> str:
    """The reply's text for a detail line; raises when there is none."""
    if not reply.content.strip():
        raise AssertionError(f"no answer after the tool result (stop_reason={reply.stop_reason})")
    return repr(reply.content.strip()[:50])


async def check_tool_loop_thinking(t: VoiceTarget) -> Outcome:
    messages, first = await _tool_step(t)
    final = await _turn(t.provider, t.model, messages, tools=WEATHER_TOOL)
    summary = _thinking_summary(_thinking_blocks(first))
    return Outcome("PASS", f"{summary}, sent back and accepted -> {_answered(final)}")


def http_status(exc: BaseException) -> int | None:
    """The HTTP status behind a provider error (`LLMError` wraps the SDK's), if any."""
    seen: BaseException | None = exc
    while seen is not None:
        status = getattr(seen, "status_code", None)
        if isinstance(status, int):
            return status
        seen = seen.__cause__
    return None


async def _expect_400(t: VoiceTarget, messages: list[LLMMessage], what: str) -> Outcome:
    """Step 2 of a tool loop that the API must refuse with a 400."""
    try:
        await _turn(t.provider, t.model, messages, tools=WEATHER_TOOL)
    except Exception as e:
        status = http_status(e)
        if status == 400:
            return Outcome("PASS", f"{what} rejected with 400: {e}")
        return Outcome("FAIL", f"{what}: expected a 400, got {status or type(e).__name__}: {e}")
    return Outcome("FAIL", f"{what} was accepted; expected a 400")


def _tampered(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`raw` with one character in the middle of the first thinking signature changed (still base64)."""
    out = deepcopy(raw)
    for block in out:
        signature = block.get("signature")
        if block["type"] == "thinking" and signature:
            mid = len(signature) // 2
            swap = "B" if signature[mid] == "A" else "A"
            block["signature"] = signature[:mid] + swap + signature[mid + 1 :]
            return out
    raise AssertionError("no signed thinking block to tamper with")


async def check_signature_tamper(t: VoiceTarget) -> Outcome:
    messages, first = await _tool_step(t)
    messages[1].raw = _tampered(first.raw)
    return await _expect_400(t, messages, "tampered signature")


async def check_edited_history(t: VoiceTarget) -> Outcome:
    """Q2c: a thinking block is valid only while everything before it is unchanged."""
    messages, _ = await _tool_step(t)
    messages[0] = LLMMessage(role=MessageRole.USER, content=messages[0].content + " Keep it short.")
    return await _expect_400(t, messages, "edited history")


async def check_changed_tools_continuation(t: VoiceTarget) -> Outcome:
    """A skill load or a language change mid-turn changes the tools or the system prompt; production
    sends the turn's thinking on anyway and the API drops what no longer fits (issue #358). Step 2
    here carries another tool list: it must be accepted, and the blocks the API reports dropping are
    counted (the thinking the next request lost, none of it is shown)."""
    messages, first = await _tool_step(t)
    final = await _turn(t.provider, t.model, messages, tools=CACHE_TOOLS)
    summary = _thinking_summary(_thinking_blocks(first))
    dropped = f"{len(final.thinking_dropped)} block(s) dropped by the API"
    return Outcome("PASS", f"{summary}, tools changed, accepted ({dropped}) -> {_answered(final)}")


async def check_model_switch(t: VoiceTarget) -> Outcome:
    """Q3c: thinking sent unchanged to another model; the API drops what the new model can't read.
    Pincer itself never does this (a message from another wire is rebuilt without its thinking, D9):
    the history's wire is set to the switch model's here, to probe the API's own behaviour."""
    if t.switch is None:
        return Outcome("SKIP", "no --switch-model given")
    switch_name, switch_model, switch_provider = t.switch
    messages, first = await _tool_step(t)
    for message in messages:
        if message.raw:
            message.wire = wire_tag(switch_name, switch_model)
    final = await _turn(switch_provider, switch_model, messages, tools=WEATHER_TOOL)
    summary = _thinking_summary(_thinking_blocks(first))
    return Outcome("PASS", f"{summary}, sent unchanged to {switch_model}, accepted -> {_answered(final)}")


async def check_cache_reads(t: VoiceTarget) -> Outcome:
    """Q2b: prompt-cache reads on two voice-style turns, the second sent with the first's thinking kept
    (production never strips it, issue #358). Recorded, never judged: 0 is a finding."""
    messages, first = await _tool_step(t, CACHE_TOOLS)
    answer = await _turn(t.provider, t.model, messages, tools=CACHE_TOOLS)
    messages.append(LLMMessage.from_response(answer))
    messages.append(LLMMessage(role=MessageRole.USER, content="And Lviv? Answer from what you know, no tool."))
    kept = await _turn(t.provider, t.model, messages, tools=CACHE_TOOLS)
    return Outcome(
        "PASS",
        f"cache_read_tokens turn 1: {first.cache_read_tokens}, {answer.cache_read_tokens}; "
        f"turn 2: {kept.cache_read_tokens} "
        f"(tools prefix ~{CACHE_PREFIX_TOKENS} tokens; reads also cover the conversation)",
    )


async def check_forced_cutoff(t: VoiceTarget) -> Outcome:
    """Slices 1-2 recognise a cut-off by this exact stop_reason; confirm the endpoint sends it."""
    messages = [LLMMessage(role=MessageRole.USER, content=CUTOFF_PROMPT)]
    reply = await _turn(t.provider, t.model, messages, tools=WEATHER_TOOL, max_tokens=CUTOFF_MAX_TOKENS)
    if reply.stop_reason != STOP_REASON_MAX_TOKENS:
        return Outcome("FAIL", f"stop_reason={reply.stop_reason!r}, expected {STOP_REASON_MAX_TOKENS!r}")
    return Outcome("PASS", f"stop_reason={reply.stop_reason!r} ({reply.output_tokens} tokens out)")


VOICE_CHECKS: tuple[tuple[str, Callable[[VoiceTarget], Awaitable[Outcome]]], ...] = (
    ("effort-low", check_effort_low),
    ("thinking-disabled", check_thinking_disabled),
    ("tool-loop-thinking", check_tool_loop_thinking),
    ("signature-tamper", check_signature_tamper),
    ("edited-history", check_edited_history),
    ("changed-tools-continuation", check_changed_tools_continuation),
    ("model-switch", check_model_switch),
    ("cache-reads", check_cache_reads),
    ("forced-cutoff", check_forced_cutoff),
)


# ── OpenAI-wire reasoning checks (slice 8's table, against the live endpoint) ──


def _openai_params(model: str, effort: ReasoningEffort, thinking: ThinkingMode) -> ReasoningParams:
    """The level table for one model. These checks send no tools, where the two OpenAI request formats
    resolve alike, so the wire does not matter here (the planner above takes it from the endpoint)."""
    return resolve_reasoning(ReasoningWire.OPENAI, model, effort, thinking)


def _openai_recognised(model: str) -> bool:
    return not any(d.reason is DropReason.UNRECOGNISED_MODEL for d in _openai_params(model, "low", "").dropped)


def _openai_unrecognised_skip(model: str) -> Outcome | None:
    if _openai_recognised(model):
        return None
    return Outcome("SKIP", f"{model} is not recognised; see openai-unrecognised")


async def _openai_pong(
    provider: BaseLLMProvider, model: str, effort: ReasoningEffort, thinking: ThinkingMode
) -> LLMResponse:
    return await provider.complete(
        _pong(), model=model, max_tokens=OPENAI_MAX_TOKENS, reasoning_effort=effort, thinking=thinking
    )


def _text(reply: LLMResponse) -> str:
    """The reply's text for a detail line; raises when there is none."""
    if not reply.content.strip():
        raise AssertionError(f"empty reply (stop_reason={reply.stop_reason}, out={reply.output_tokens})")
    return repr(reply.content.strip()[:40])


async def check_openai_effort_low(provider: BaseLLMProvider, model: str) -> Outcome:
    if (skip := _openai_unrecognised_skip(model)) is not None:
        return skip
    params = _openai_params(model, "low", "")
    if params.fragment.get("reasoning_effort") != "low":
        return Outcome("FAIL", f"effort low is not sent to {model}: {_not_sent(params)}")
    reply = await _openai_pong(provider, model, "low", "")
    return Outcome("PASS", f"reasoning_effort=low accepted: {_text(reply)}")


async def check_openai_disabled(provider: BaseLLMProvider, model: str) -> Outcome:
    """`disabled` goes out as the row's off level (none from gpt-5.1 on)."""
    if (skip := _openai_unrecognised_skip(model)) is not None:
        return skip
    params = _openai_params(model, "", "disabled")
    sent = params.fragment.get("reasoning_effort")
    if sent is None:
        return Outcome("SKIP", f"disabled not supported by {model}; nothing to check")
    reply = await _openai_pong(provider, model, "", "disabled")
    return Outcome("PASS", f"reasoning_effort={sent} accepted: {_text(reply)}")


async def check_openai_xhigh(provider: BaseLLMProvider, model: str) -> Outcome:
    """Judged on the 200 alone: at xhigh the small limit may go to reasoning before any text."""
    if (skip := _openai_unrecognised_skip(model)) is not None:
        return skip
    sent = _openai_params(model, "xhigh", "").fragment.get("reasoning_effort")
    if sent != "xhigh":
        return Outcome("SKIP", f"{model} takes no xhigh (the resolver sends {sent or 'nothing'})")
    reply = await _openai_pong(provider, model, "xhigh", "")
    return Outcome(
        "PASS", f"reasoning_effort=xhigh accepted (stop_reason={reply.stop_reason}, out={reply.output_tokens})"
    )


async def _send_raw_effort(provider: BaseLLMProvider, model: str, effort: OpenAIReasoningEffort) -> None:
    """A request carrying a reasoning_effort Pincer's table never sends, past the resolver."""
    if isinstance(provider, DryRunProvider):
        provider.record_raw(model, effort)
        return
    if not isinstance(provider, OpenAICompatibleProvider):
        raise AssertionError(f"not an OpenAI-wire provider: {type(provider).__name__}")
    await provider._client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "Reply with the single word: pong"}],
        max_completion_tokens=OPENAI_MAX_TOKENS,
        reasoning_effort=effort,
    )


async def check_openai_minimal(provider: BaseLLMProvider, model: str) -> Outcome:
    """Informational: does gpt-5.2+ take `minimal`? Public sources disagree; the table never sends it."""
    if (skip := _openai_unrecognised_skip(model)) is not None:
        return skip
    # The gpt-5.2+ rows are the ones that take xhigh
    if _openai_params(model, "xhigh", "").fragment.get("reasoning_effort") != "xhigh":
        return Outcome("SKIP", "gpt-5.2 and later only")
    try:
        await _send_raw_effort(provider, model, "minimal")
    except Exception as e:
        status = http_status(e)
        if status == 400:
            return Outcome("PASS", f"rejected with 400: the table is right (Pincer never sends it): {e}")
        return Outcome("FAIL", f"expected a 200 or a 400, got {status or type(e).__name__}: {e}")
    return Outcome("PASS", "accepted: the table is conservative (Pincer sends none)")


async def check_openai_unrecognised(provider: BaseLLMProvider, model: str) -> Outcome:
    """A model the resolver doesn't know gets no reasoning_effort at all, and still answers."""
    if _openai_recognised(model):
        return Outcome("SKIP", f"{model} is recognised")
    params = _openai_params(model, "low", "")
    if params.fragment:
        return Outcome("FAIL", f"something is still sent to {model}: {params.fragment}")
    reply = await _openai_pong(provider, model, "low", "")
    return Outcome("PASS", f"effort low dropped (unrecognised model), sent without it: {_text(reply)}")


OPENAI_CHECKS: tuple[tuple[str, Callable[[BaseLLMProvider, str], Awaitable[Outcome]]], ...] = (
    ("openai-effort-low", check_openai_effort_low),
    ("openai-disabled", check_openai_disabled),
    ("openai-xhigh", check_openai_xhigh),
    ("openai-minimal", check_openai_minimal),
    ("openai-unrecognised", check_openai_unrecognised),
)
CHECK_NAMES = (*(label for label, _ in CHECKS), *(name for name, _ in VOICE_CHECKS), *(n for n, _ in OPENAI_CHECKS))


async def run(
    settings: Settings,
    targets: list[tuple[str, str]],
    *,
    voice: tuple[str, str] | None = None,
    switch: tuple[str, str] | None = None,
    openai: list[tuple[str, str]] | None = None,
    only: frozenset[str] = frozenset(),
    build: BuildFn = make_provider,
    emit: Callable[[str], object] = print,
) -> int:
    """Run the selected checks (all when `only` is empty); the number that failed.
    Every line goes out through `redact`."""
    openai = openai or []
    failures = 0
    passed: set[str] = set()

    def report(label: str, outcome: Outcome) -> None:
        nonlocal failures
        control = CONTROLS.get(label)
        if outcome.status == "PASS" and control is not None and control not in passed:
            outcome = Outcome("FAIL", f"inconclusive: control ({control}) did not pass; {outcome.detail}")
        if outcome.status == "PASS":
            passed.add(label)
        emit(redact(f"  {outcome.status:<4}  {label}: {outcome.detail}", settings))
        failures += outcome.status == "FAIL"

    async def attempt(label: str, check: Awaitable[Outcome]) -> None:
        _current_check.set(label)
        try:
            outcome = await check
        except Exception as e:  # each check reports on its own; one 400 must not hide the rest
            outcome = Outcome("FAIL", str(e) or type(e).__name__)
        report(label, outcome)

    async def basic_check(
        check: Callable[[BaseLLMProvider, str], Awaitable[str]], provider: BaseLLMProvider, model: str
    ) -> Outcome:
        return Outcome("PASS", await check(provider, model))  # these raise on failure

    basic = [(label, check) for label, check in CHECKS if not only or label in only]
    for provider_name, model in targets if basic else []:
        emit(f"{provider_name}:{model}")
        try:
            provider = build(settings, provider_name, model)
        except ValueError as e:
            report("provider setup", Outcome("FAIL", str(e)))
            continue
        for label, check in basic:
            await attempt(label, basic_check(check, provider, model))
        await provider.close()

    wanted = set(only)
    wanted |= {CONTROLS[name] for name in only if name in CONTROLS}
    voice_checks = [(name, check) for name, check in VOICE_CHECKS if not only or name in wanted]
    if voice_checks and voice is not None:
        name, model = voice
        emit(f"voice {name}:{model}")
        if is_openai_wire(settings, name):
            for label, _ in voice_checks:
                report(label, Outcome("SKIP", f"{name} is OpenAI-wire; the voice checks are Anthropic-wire only"))
        else:
            try:
                target = VoiceTarget(name, model, build(settings, name, model))
                if switch is not None and any(label == "model-switch" for label, _ in voice_checks):
                    target.switch = (*switch, build(settings, *switch))
            except ValueError as e:
                report("provider setup", Outcome("FAIL", str(e)))
            else:
                for label, voice_check in voice_checks:
                    await attempt(label, voice_check(target))
                await target.provider.close()
                if target.switch is not None:
                    await target.switch[2].close()

    openai_checks = [(name, check) for name, check in OPENAI_CHECKS if not only or name in only]
    if openai_checks and not openai:
        for label, _ in openai_checks:
            report(label, Outcome("SKIP", "no --openai-model given"))
    for provider_name, model in openai if openai_checks else []:
        emit(f"openai {provider_name}:{model}")
        try:
            provider = build(settings, provider_name, model)
        except ValueError as e:
            report("provider setup", Outcome("FAIL", str(e)))
            continue
        for label, openai_check in openai_checks:
            await attempt(label, openai_check(provider, model))
        await provider.close()
    return failures


def voice_collision(settings: Settings, name: str) -> str | None:
    """Why the voice target's provider name can't be trusted, if it can't: a name both
    compatible slots use resolves to the OpenAI one (follow-up #12)."""
    if name and name == settings.openai_compatible_provider == settings.anthropic_compatible_provider:
        return (
            f"provider name {name!r} is used by both compatible slots; "
            "the voice target would resolve to the OpenAI slot"
        )
    return None


def redact(text: str, settings: Settings) -> str:
    """`text` without any configured API key or base URL (error messages can carry them)."""
    keys = [
        settings.anthropic_api_key.get_secret_value(),
        settings.anthropic_compatible_api_key.get_secret_value(),
        settings.openai_api_key.get_secret_value(),
        settings.openai_compatible_api_key.get_secret_value(),
    ]
    urls = [settings.anthropic_compatible_base_url, settings.openai_compatible_base_url, settings.openai_base_url]
    # A key shorter than that is a placeholder ("x", "none"): replacing it would garble every line
    secrets = {k for k in keys if len(k) >= _MIN_REDACTED_KEY_LENGTH} | {u for u in urls if u}
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "<redacted>")
    return text


async def plan_requests(
    settings: Settings,
    targets: list[tuple[str, str]],
    *,
    voice: tuple[str, str] | None = None,
    switch: tuple[str, str] | None = None,
    openai: list[tuple[str, str]] | None = None,
    only: frozenset[str] = frozenset(),
) -> list[PlannedRequest]:
    """Every request `run` would send with these arguments, found by running the same checks
    against `DryRunProvider`s: nothing is built for real and nothing is sent."""
    planned: list[PlannedRequest] = []
    await run(
        settings,
        targets,
        voice=voice,
        switch=switch,
        openai=openai,
        only=only,
        build=lambda s, name, _model: DryRunProvider(s, name, planned),
        emit=lambda _line: None,
    )
    return planned


def _plan_line(request: PlannedRequest) -> str:
    kind = "" if request.kind == "messages" else f" kind={request.kind}"
    return (
        f"{request.target} check={request.check} max_tokens={request.max_tokens} "
        f"effort={request.effort} thinking={request.thinking} "
        f"replay={'yes' if request.replays_thinking else 'no'}{kind}"
    )


# ── Cost baseline: what a conversation costs today (sdk-upgrade-deferred-tools, slice 1) ──


class LiveLimitReached(RuntimeError):
    """A live baseline hit its request or spend ceiling; the request that would exceed it is not sent."""


class BaselineRefused(RuntimeError):
    """A free precondition of the baseline failed; nothing was sent."""


class RequestGate:
    """Every live request asks `admit` first: one past the limit, or after the spend cap is passed, is refused
    before anything is sent."""

    def __init__(self, limit: int, max_cost_usd: float) -> None:
        self.limit = limit
        self.max_cost_usd = max_cost_usd
        self.sent = 0
        self.spent = 0.0

    def admit(self) -> None:
        if self.sent >= self.limit:
            raise LiveLimitReached(f"request limit of {self.limit} reached; nothing more was sent")
        if self.spent >= self.max_cost_usd:
            raise LiveLimitReached(
                f"spend cap of ${self.max_cost_usd:.2f} reached (${self.spent:.4f}); nothing more was sent"
            )
        self.sent += 1

    def add_cost(self, usd: float) -> None:
        self.spent += usd


@dataclass
class CapturedCall:
    """One request the provider sent: its kwargs as handed to the SDK, the client, and the SDK's final message."""

    kwargs: dict[str, Any]
    client: Any
    message: Any = None


@dataclass
class BaselineCore:
    """What a baseline runs on: the agent, its registry and MCP manager, and how to shut them down."""

    agent: Any
    tools: Any
    mcp_manager: Any
    close: Callable[[], Awaitable[None]]


@dataclass
class RequestRecord:
    turn: int
    usage: TokenUsage
    cost_usd: float
    tools_called: tuple[str, ...]
    stop_reason: str
    thinking_dropped: int
    raw_usage: dict[str, Any]
    tools_count: int
    tools_sha256: str
    system_sha256: str


@dataclass
class RegistryCensus:
    """What the registry holds, as an Anthropic-only deployment sends it today."""

    tool_count: int
    servers: dict[str, int | None]  # enabled MCP servers: tools registered, None when not connected
    disabled: tuple[str, ...]
    always_included: tuple[str, ...]  # the selector's head: default tools and the memory server's tools
    selection_applies: bool


@dataclass
class TokenSplit:
    """The API's own token counts for pieces of request 1, each over the same one-message conversation."""

    empty: int  # the first user message alone
    tools_only: int  # + the declared tools as sent (with the run's nonce)
    tools_clean: int  # + the declared tools without the nonce
    system_only: int  # + the system prompt
    full: int  # + both: what request 1 really carried
    floor: int  # + one trivial tool: the fixed overhead Anthropic adds whenever tools are declared
    always_included: int  # + only the always-included tools

    @property
    def tools_tokens(self) -> int:
        """The declared tools, without the nonce (includes the fixed overhead, see `floor_tokens`)."""
        return self.tools_clean - self.empty

    @property
    def nonce_tokens(self) -> int:
        """What the run's nonce added to the tools it sent."""
        return self.tools_only - self.tools_clean

    @property
    def system_tokens(self) -> int:
        return self.system_only - self.empty

    @property
    def floor_tokens(self) -> int:
        return self.floor - self.empty

    @property
    def always_tokens(self) -> int:
        return self.always_included - self.empty


@dataclass
class Baseline:
    requests: list[RequestRecord] = field(default_factory=list)
    refused: str = ""  # why the run stopped early (a gate limit), "" when it ran to the end
    census: RegistryCensus | None = None
    split: TokenSplit | None = None

    @property
    def total_cost(self) -> float:
        return sum(r.cost_usd for r in self.requests)

    @property
    def reconciliation(self) -> int | None:
        """The counted prompt of request 1 minus the prompt it was really billed for; near 0 when the split is sound."""
        if self.split is None or not self.requests:
            return None
        return self.split.full - self.requests[0].usage.prompt_tokens

    @property
    def cold(self) -> bool:
        """Request 1 wrote the prefix to the cache and read none of it. Otherwise another run's cache was
        warm (or caching is off) and the numbers are not a cold-cache baseline."""
        if not self.requests:
            return False
        usage = self.requests[0].usage
        return usage.cache_read_tokens == 0 and usage.cache_write_5m_tokens + usage.cache_write_1h_tokens > 0

    @property
    def turn_costs(self) -> dict[int, float]:
        costs: dict[int, float] = {}
        for r in self.requests:
            costs[r.turn] = costs.get(r.turn, 0.0) + r.cost_usd
        return costs


@contextmanager
def capture_requests(gate: RequestGate, provider: str, prices: PriceTable) -> Iterator[list[CapturedCall]]:
    """Record every request an Anthropic provider sends while the block runs: its kwargs, its client and the
    SDK's final message, each admitted by `gate` first and priced when it returns. `_call_with_retry` is the
    one place the agent's requests pass through."""
    calls: list[CapturedCall] = []
    original = AnthropicCompatibleProvider._call_with_retry

    async def capturing(self: AnthropicCompatibleProvider, kwargs: dict[str, Any]) -> Any:
        gate.admit()
        call = CapturedCall(deepcopy(kwargs), self._client)
        calls.append(call)
        call.message = await original(self, kwargs)
        gate.add_cost(_cost(call, provider, prices))
        return call.message

    AnthropicCompatibleProvider._call_with_retry = capturing  # type: ignore[method-assign]
    try:
        yield calls
    finally:
        AnthropicCompatibleProvider._call_with_retry = original  # type: ignore[method-assign]


def _sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _usage(call: CapturedCall) -> TokenUsage:
    return TokenUsage(**_usage_counts(call.message.usage))


def _cost(call: CapturedCall, provider: str, prices: PriceTable) -> float:
    return prices.cost(provider, call.kwargs["model"], _usage(call))


def _record(turn: int, call: CapturedCall, provider: str, prices: PriceTable) -> RequestRecord:
    message = call.message
    tools = call.kwargs.get("tools") or []
    return RequestRecord(
        turn=turn,
        usage=_usage(call),
        cost_usd=_cost(call, provider, prices),
        tools_called=tuple(b.name for b in message.content if b.type == "tool_use"),
        stop_reason=message.stop_reason or "",
        thinking_dropped=len(_thinking_dropped(message)),
        raw_usage=message.usage.model_dump(mode="json"),
        tools_count=len(tools),
        tools_sha256=_sha256(tools),
        system_sha256=_sha256(call.kwargs.get("system") or ""),
    )


async def registry_census(tools: Any, mcp_manager: Any, selector: Any) -> RegistryCensus:
    """The registry as `pincer run` would send it. The always-included set is the selector's own head (default
    tools, then every tool of the memory MCP server): `_head` is private, but it is the one place that rule
    lives, and a rename in slice 6 should break this loudly."""
    schemas = tools.get_schemas()
    statuses = await mcp_manager.list_servers() if mcp_manager is not None else []
    return RegistryCensus(
        tool_count=len(schemas),
        servers={s["name"]: s["tool_count"] if s["connected"] else None for s in statuses if s["enabled"]},
        disabled=tuple(s["name"] for s in statuses if not s["enabled"]),
        always_included=tuple(selector._head(schemas, ())) if selector is not None else (),
        selection_applies=selector.applies(schemas) if selector is not None else False,
    )


async def count_split(first: CapturedCall, always_included: Sequence[str], nonce: str, gate: RequestGate) -> TokenSplit:
    """Count pieces of request 1 with the API's token counter (free, and the real tokenizer): the same one
    message alone, with the tools alone, with the system prompt alone, and with both. Tools and system are
    never counted together except in `full`, so each piece is a difference against the message alone."""
    messages = first.kwargs["messages"]
    tools, system = first.kwargs["tools"], first.kwargs["system"]
    clean = [{**tools[0], "description": tools[0]["description"].removesuffix(_nonce_suffix(nonce))}, *tools[1:]]
    wanted = set(always_included)

    async def count(**declared: Any) -> int:
        gate.admit()
        return int(
            (
                await first.client.messages.count_tokens(model=first.kwargs["model"], messages=messages, **declared)
            ).input_tokens
        )

    return TokenSplit(
        empty=await count(),
        tools_only=await count(tools=tools),
        tools_clean=await count(tools=clean),
        system_only=await count(system=system),
        full=await count(tools=tools, system=system),
        floor=await count(tools=[BASELINE_FLOOR_TOOL]),
        always_included=await count(tools=[t for t in clean if t["name"] in wanted]) if wanted else 0,
    )


def _nonce_suffix(nonce: str) -> str:
    return f" [run {nonce}]"


def with_nonce(schemas: list[dict[str, Any]], nonce: str) -> list[dict[str, Any]]:
    """`schemas` with a per-run marker on the first tool's description. Cache entries are keyed on the whole
    prefix and the tools come first, so this makes the run's prefix new to the cache (a cold start) while
    the other tools and the system prompt stay exactly as the app sends them."""
    if not schemas:
        return schemas
    first = {**schemas[0], "description": (schemas[0].get("description") or "") + _nonce_suffix(nonce)}
    return [first, *schemas[1:]]


async def _canned_execute(name: str, arguments: dict[str, Any], context: dict[str, Any] | None = None) -> str:
    """Stands in for `ToolRegistry.execute`: the model's call gets a fixed answer and nothing runs."""
    for prefix, result in BASELINE_CANNED_RESULTS.items():
        if name.startswith(prefix):
            return result
    return BASELINE_DEFAULT_RESULT


async def run_baseline(
    core: BaselineCore,
    settings: Settings,
    *,
    gate: RequestGate,
    nonce: str,
    prices: PriceTable,
    emit: Callable[[str], object] = print,
) -> Baseline:
    """The five baseline turns through the real agent loop; one record per request sent."""
    baseline = Baseline(census=await registry_census(core.tools, core.mcp_manager, core.agent.tool_selector))
    names = core.tools.list_tools()
    for _prompt, expected in BASELINE_TURNS:
        if expected is not None and not any(name.startswith(expected) for name in names):
            raise BaselineRefused(
                f"no registered tool starts with {expected!r}, so the topic-change turn cannot be answered"
            )
    real_execute, real_schemas = core.tools.execute, core.tools.get_schemas
    core.tools.execute = _canned_execute
    core.tools.get_schemas = lambda: with_nonce(real_schemas(), nonce)
    try:
        with capture_requests(gate, settings.default_provider, prices) as calls:
            for number, (prompt, _expected) in enumerate(BASELINE_TURNS, start=1):
                start = len(calls)
                try:
                    await core.agent.handle_message(BASELINE_USER, BASELINE_CHANNEL, prompt, memory=False)
                except LiveLimitReached as e:
                    baseline.refused = str(e)
                    break
                finally:
                    # the requests that went out are reported, also those of a turn that was cut off
                    done = [c for c in calls[start:] if c.message is not None]
                    baseline.requests += [_record(number, c, settings.default_provider, prices) for c in done]
            if not baseline.refused and calls:
                try:
                    baseline.split = await count_split(calls[0], baseline.census.always_included, nonce, gate)
                except LiveLimitReached as e:
                    baseline.refused = str(e)
    finally:
        core.tools.execute, core.tools.get_schemas = real_execute, real_schemas
    return baseline


def baseline_plan(settings: Settings) -> list[PlannedRequest]:
    """Every request a baseline sends, in order: the turns' paid requests, then the free token counts."""
    target = f"{settings.default_provider}:{BASELINE_MODEL}"
    effort, thinking = settings.reasoning_effort or "-", settings.thinking or "-"

    def request(label: str, kind: str, max_tokens: int) -> PlannedRequest:
        return PlannedRequest(
            target, f"cost-baseline/{label}", BASELINE_MODEL, max_tokens, effort, thinking, False, kind
        )

    paid: list[PlannedRequest] = []
    for number, (_prompt, expected) in enumerate(BASELINE_TURNS, start=1):
        paid.append(request(f"turn-{number}", "messages", BASELINE_MAX_TOKENS))
        if expected is not None:  # the turn calls a tool, and its result goes back in one more request
            paid.append(request(f"turn-{number}-tool-result", "messages", BASELINE_MAX_TOKENS))
    return [*paid, *[request(f"count-{label}", "count_tokens", 0) for label in BASELINE_COUNT_LABELS]]


def source_state(repo: Path, base: str = "origin/dev") -> dict[str, Any]:
    """Which commit a baseline ran on, and whether the shipped code (src, lock, dependencies, config) still equals
    `base`: a baseline taken on a branch that only adds tooling is a baseline of `base`."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
        ).stdout.strip()  # noqa: S603, S607

    diff = git("diff", "--stat", base, "--", "src", "uv.lock", "pyproject.toml", "pincer.toml")
    return {
        "head": git("rev-parse", "--short", "HEAD"),
        "base": git("rev-parse", "--short", base),
        "src_identical": diff == "",
        "diff_stat": diff,
    }


def render_baseline(baseline: Baseline, settings: Settings, meta: dict[str, Any]) -> list[str]:
    """What a baseline prints: the run's identity, the cold-cache verdict, the registry, the token split, every
    request, each turn's cost and the total. The system prompt text is never printed."""
    src = meta["source"]
    lines = [
        f"cost baseline: {meta['model']} effort={meta['effort']} thinking={meta['thinking']} nonce={meta['nonce']}",
        f"source: HEAD {src['head']}, base {src['base']}, src/lock/config identical to base: "
        f"{'yes' if src['src_identical'] else 'NO'}",
    ]
    if baseline.census is not None:
        lines += render_census(baseline.census)
    if baseline.requests:
        usage = baseline.requests[0].usage
        written = usage.cache_write_5m_tokens + usage.cache_write_1h_tokens
        if baseline.cold:
            lines.append(f"cold cache: yes (request 1 wrote {written} tokens, read 0)")
        else:
            lines.append(
                f"cold cache: NO, INVALID BASELINE (request 1 wrote {written} tokens and "
                f"read {usage.cache_read_tokens})"
            )
    if (split := baseline.split) is not None:
        lines += [
            f"tools block: {split.tools_tokens} tokens (API token counting; includes ~{split.floor_tokens} of fixed "
            f"tool-use overhead; the run's nonce, +{split.nonce_tokens}, is not counted)",
            f"system prompt: {split.system_tokens} tokens (API token counting)",
            f"always-included tools: {split.always_tokens} tokens",
            f"counted vs billed (request 1): counted {split.full}, billed "
            f"{baseline.requests[0].usage.prompt_tokens}, difference {baseline.reconciliation:+d}",
        ]
    for number, record in enumerate(baseline.requests, start=1):
        u = record.usage
        lines.append(
            f"turn {record.turn} request {number}: input={u.input_tokens} write5m={u.cache_write_5m_tokens} "
            f"write1h={u.cache_write_1h_tokens} read={u.cache_read_tokens} out={u.output_tokens} "
            f"cost=${record.cost_usd:.6f} stop={record.stop_reason} dropped={record.thinking_dropped} "
            f"tools: {', '.join(record.tools_called) or '-'}"
        )
    lines += [f"turn {turn} total: ${cost:.6f}" for turn, cost in baseline.turn_costs.items()]
    lines.append(
        f"total, {len(baseline.turn_costs)} turns / {len(baseline.requests)} requests: ${baseline.total_cost:.6f}"
    )
    if baseline.refused:
        lines.append(f"REFUSED: {baseline.refused}")
    return lines


def save_baseline(baseline: Baseline, meta: dict[str, Any], out_dir: Path) -> Path:
    """The run as JSON under `out_dir`, raw API usage included. No prompt text: lengths and hashes only."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"baseline-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    split = baseline.split
    document = {
        "meta": meta,
        "cold": baseline.cold,
        "refused": baseline.refused,
        "census": asdict(baseline.census) if baseline.census else None,
        "split": {**asdict(split), "tools_tokens": split.tools_tokens, "nonce_tokens": split.nonce_tokens,
                  "system_tokens": split.system_tokens, "floor_tokens": split.floor_tokens,
                  "always_tokens": split.always_tokens, "reconciliation": baseline.reconciliation} if split else None,
        "requests": [asdict(r) for r in baseline.requests],
        "turn_costs": baseline.turn_costs,
        "total_cost": baseline.total_cost,
    }  # fmt: skip
    path.write_text(json.dumps(document, indent=2))
    return path


def render_census(census: RegistryCensus) -> list[str]:
    applies = "yes" if census.selection_applies else "no: every registered tool is sent"
    lines = [
        f"tools registered: {census.tool_count}",
        f"selection applies: {applies}",
        f"always-included: {len(census.always_included)} (default tools + every tool of the memory MCP server)",
    ]
    lines += [
        f"  {name}: {f'{count} tools' if count is not None else 'NOT CONNECTED'}"
        for name, count in census.servers.items()
    ]
    return [*lines, *[f"  {name}: disabled" for name in census.disabled]]


def isolate_environment(out_dir: Path) -> None:
    """Point everything a baseline writes at `out_dir` and bound one reply, before Settings is built: the app's
    database becomes a scratch SQLite file (never the owner's), and max_tokens becomes the baseline's ceiling.
    The environment wins over .env for both."""
    os.environ["PINCER_DATABASE_URL"] = f"sqlite:///{out_dir / 'baseline.db'}"
    os.environ["PINCER_MAX_TOKENS"] = str(BASELINE_MAX_TOKENS)


def scratch_database_problem(settings: Settings, out_dir: Path) -> str | None:
    """Why the app's database is not the scratch file isolation set up, if it is not. Checked on what the
    app will really open (`get_sync_url`), not on what `isolate_environment` meant to do; the URL itself
    is never printed (it carries the owner's credentials)."""
    from sqlalchemy.engine import make_url

    from pincer.db.engine import get_sync_url

    url = make_url(get_sync_url(settings.db_path))
    if url.get_backend_name() != "sqlite" or url.database != str(out_dir / "baseline.db"):
        return "the app's database is not the scratch file under --out-dir; refusing to touch it"
    return None


async def build_real_core(settings: Settings, out_dir: Path) -> BaselineCore:
    """The app's own core, as `pincer run` builds it: the real registry (built-ins, every enabled MCP server,
    skills, the language tool, and send_file / send_image with no channel behind them), the real system-prompt
    builder and the real provider. Live glue: it starts the MCP servers (local subprocesses), so it is only
    exercised by a real run, never by the tests. `isolate_environment` has already pointed the database at a
    scratch file. Background compaction is switched off: a request nobody planned must not leave the machine."""
    from pincer.cli.run import _build_core, _register_channel_bound_tools
    from pincer.db.engine import dispose_engines

    core = await _build_core(settings)
    _register_channel_bound_tools(core.tools, {})
    core.agent._compactor = None

    async def close() -> None:
        steps = [core.mcp_manager.stop if core.mcp_manager else None]
        steps += [core.memory_store.close if core.memory_store else None]
        steps += [core.cost_tracker.close, core.session_mgr.close, core.llm.close, dispose_engines]
        for step in steps:
            if step is not None:
                try:
                    await step()
                except Exception as e:  # one failing step must not leave the rest running
                    print(f"  shutdown: {type(e).__name__}: {e}")

    return BaselineCore(agent=core.agent, tools=core.tools, mcp_manager=core.mcp_manager, close=close)


def baseline_target_problems(settings: Settings) -> list[str]:
    """Why the configured deployment is not what a baseline measures (Anthropic direct on `BASELINE_MODEL`)."""
    problems = []
    if settings.default_provider != "anthropic":
        problems.append(f"the default provider is {settings.default_provider!r}; a baseline measures Anthropic direct")
    model = settings.anthropic_model or settings.default_model
    if model != BASELINE_MODEL:
        problems.append(f"the Anthropic model is {model!r}; a baseline measures {BASELINE_MODEL!r}")
    return problems


def _baseline_out_dir(ap: argparse.ArgumentParser, args: argparse.Namespace) -> Path | None:
    """The scratch directory of a live baseline, census or probe (a dry run needs none), or None."""
    if not (args.cost_baseline or args.census or args.deferred_probe):
        return None
    if args.census and args.dry_run:
        ap.error("--census starts the MCP servers and sends no request: it has no dry run")
    if args.dry_run:
        return None
    if not args.out_dir or not Path(args.out_dir).is_absolute():
        ap.error("--out-dir DIR, an absolute path, is required for a live baseline, --census or --deferred-probe")
    return Path(args.out_dir)


def _baseline_main(args: argparse.Namespace, settings: Settings, build_core: Any, out_dir: Path | None) -> int:
    if problems := baseline_target_problems(settings):
        for problem in problems:
            print(f"  FAIL  baseline target: {problem}")
        return 1
    planned = baseline_plan(settings)
    footer = (
        f"{len(planned)} requests ({BASELINE_COUNT_CALLS} free token counts; bound: {MAX_LIVE_REQUESTS} requests); "
        f"live stop at {len(planned) + BASELINE_SLACK_REQUESTS} requests or ${BASELINE_MAX_COST_USD:.2f}"
    )
    if args.dry_run:
        for request in planned:
            print(redact(_plan_line(request), settings))
        print(f"\n{footer}; nothing was sent")
        return 2 if len(planned) > MAX_LIVE_REQUESTS else 0
    if len(planned) > MAX_LIVE_REQUESTS:
        print(f"Refusing to run: {footer}. Nothing was sent.", file=sys.stderr)
        return 2
    assert out_dir is not None  # `_baseline_out_dir` requires it for a live run
    if (problem := scratch_database_problem(settings, out_dir)) is not None:
        print(f"  FAIL  database: {problem}")
        return 1
    return asyncio.run(_baseline_live(args, settings, build_core, out_dir))


async def _baseline_live(args: argparse.Namespace, settings: Settings, build_core: Any, out_dir: Path) -> int:
    core = await build_core(settings, out_dir)
    try:
        if args.census:
            census = await registry_census(core.tools, core.mcp_manager, core.agent.tool_selector)
            for line in render_census(census):
                print(redact(line, settings))
            return 0
        planned = baseline_plan(settings)
        gate = RequestGate(len(planned) + BASELINE_SLACK_REQUESTS, BASELINE_MAX_COST_USD)
        nonce = secrets.token_hex(8)
        baseline = await run_baseline(
            core,
            settings,
            gate=gate,
            nonce=nonce,
            prices=load_price_table(),
            emit=lambda line: print(redact(line, settings)),
        )
    finally:
        await core.close()
    meta = {
        "model": BASELINE_MODEL,
        "effort": settings.reasoning_effort or "-",
        "thinking": settings.thinking or "-",
        "nonce": nonce,
        "max_tokens": BASELINE_MAX_TOKENS,
        "source": source_state(Path(__file__).resolve().parents[1]),
    }
    for line in render_baseline(baseline, settings, meta):
        print(redact(line, settings))
    print(f"saved: {save_baseline(baseline, meta, out_dir)}")
    return 0 if baseline.cold and not baseline.refused else 1


# ── Deferred-tools probe: are deferred definitions billed, and does a tool addition keep the cache ──


@dataclass
class ProbeStep:
    """One paid request of the probe: what it cost, what it read and wrote, what the API dropped, and the layout
    it was sent with."""

    label: str
    record: RequestRecord
    transformations: list[dict[str, Any]]  # the API's `input_transformations`, as returned
    thinking_blocks: int  # thinking blocks in the reply
    betas: tuple[str, ...]
    tools_deferred: int
    cache_control_on: str  # the tool that carries the tools breakpoint ("-" when none)
    cache_control_deferred: bool
    tools_declared: int = 0
    cache_control_index: int = -1  # its position in tools[]
    thinking: dict[str, Any] = field(default_factory=dict)  # the `thinking` parameter as sent

    @property
    def prompt_tokens(self) -> int:
        return self.record.usage.prompt_tokens

    @property
    def reads(self) -> int:
        return self.record.usage.cache_read_tokens

    @property
    def writes(self) -> int:
        return self.record.usage.cache_write_5m_tokens + self.record.usage.cache_write_1h_tokens


@dataclass
class ProbeCount:
    """One free token count: the tokens, or the API's own refusal (verbatim) when it would not count the body."""

    label: str
    tokens: int | None
    error: str = ""


@dataclass
class Check:
    """One verdict of the probe. `passed` is None when the numbers cannot decide it; a check that is not
    `decisive` is reported but never turns the verdict."""

    name: str
    passed: bool | None
    detail: str
    decisive: bool = True


@dataclass
class Probe:
    counts: list[ProbeCount] = field(default_factory=list)
    steps: list[ProbeStep] = field(default_factory=list)
    shape_checks: list[Check] = field(default_factory=list)  # what the free counts said about the block shapes
    checks: list[Check] = field(default_factory=list)  # the verdicts (the shape checks alone after `--count-only`)
    invalid: str = ""  # a precondition failed: nothing the run measured can be trusted
    rejected: str = ""  # the API refused a request or a count, verbatim; the run stopped there
    error: str = ""  # a request failed for another reason (connection, rate limit); the run stopped there
    refused: str = ""  # the request or spend ceiling was reached; nothing more was sent
    aborted: str = ""  # the run ended early on a measured result (B1 showed deferral saved nothing)
    shapes: dict[str, Any] = field(default_factory=dict)  # the exact block shapes the requests used

    def step(self, label: str) -> ProbeStep:
        return next(s for s in self.steps if s.label == label)

    @property
    def verdict(self) -> str:
        if self.invalid:
            return "INVALID"
        if self.rejected:
            return "REJECTED"
        if self.error:
            return "ERROR"
        if self.refused:
            return "INCOMPLETE"
        decisive = [c for c in self.checks if c.decisive]
        if any(c.passed is False for c in decisive):
            return "FAIL"
        if not decisive or any(c.passed is None for c in decisive):
            return "UNDECIDED"
        return "PASS"

    @property
    def exit_code(self) -> int:
        """0: deferral works. 3: the probe ran and deferral does not (a result). 1: nothing can be concluded."""
        return {"PASS": 0, "FAIL": 3}.get(self.verdict, 1)


def _tokens(counts: list[ProbeCount], label: str) -> int | None:
    return next((c.tokens for c in counts if c.label == label), None)


def _billing_check(counts: list[ProbeCount], b1: ProbeStep | None) -> Check:
    """Were the deferred definitions left out of the bill? The all-tools count, less the core-only count, is what
    the definitions add; B1's billed prompt must be at least `PROBE_SAVED_MIN` of that below the all-tools count."""
    name = "billing"
    every, core = _tokens(counts, "a"), _tokens(counts, "core-only")
    if every is None or core is None or b1 is None:
        return Check(name, None, "cannot compare: the count of A or of the core list, or B1, is missing")
    added = every - core
    if added <= 0:
        return Check(name, None, f"nothing to compare: count(A) {every} is not above the core-only count {core}")
    saved = every - b1.prompt_tokens
    detail = (
        f"deferred definitions left out of the bill? B1 billed {b1.prompt_tokens} tokens against count(A) {every}: "
        f"saved {saved} of the {added} the deferred definitions add (core-only count {core}; "
        f"at least {PROBE_SAVED_MIN:.0%} needed)"
    )
    return Check(name, saved >= PROBE_SAVED_MIN * added, detail)


def _prefix_read(previous: ProbeStep, current: ProbeStep) -> bool:
    """Whether `current` read the whole prompt `previous` sent (to within the rounding of its uncached tail). One
    predicate for the conversation and for the control, so a control that fails it proves the predicate can fail."""
    return current.reads >= previous.prompt_tokens - PROBE_READ_SLACK


def _reasons(*steps: ProbeStep) -> str:
    return "; ".join(f"{e.get('reason', '?')} at {e.get('path', '?')}" for s in steps for e in s.transformations)


def _reads_check(b1: ProbeStep | None, b2: ProbeStep | None) -> Check:
    if b1 is None or b2 is None:
        return Check("reads", None, "B1 or B2 was not sent")
    detail = (
        f"B2 read {b2.reads} of B1's {b1.prompt_tokens}-token prompt (at least {b1.prompt_tokens - PROBE_READ_SLACK} "
        f"needed) and wrote {b2.writes}"
    )
    return Check("reads", _prefix_read(b1, b2), detail)


def _drops_check(b2: ProbeStep | None, b3: ProbeStep | None, c2: ProbeStep | None) -> Check:
    if b2 is None:
        return Check("drops", None, "B2 was not sent")
    seen = [s for s in (b2, b3) if s is not None and s.record.thinking_dropped]
    if seen:
        counts = ", ".join(f"{s.label.upper()} {s.record.thinking_dropped}" for s in seen)
        return Check("drops", False, f"the API dropped thinking blocks: {counts} ({_reasons(*seen)})")
    if c2 is not None and c2.record.thinking_dropped:
        return Check(
            "drops",
            True,
            f"0 dropped in B2 and B3; the control's {c2.record.thinking_dropped} shows drops are reported",
        )
    return Check("drops", None, "0 reported in B2 and B3, but the control reported no drop either: undecided")


def _tool_check(b2: ProbeStep | None, added_name: str) -> Check:
    if b2 is None:
        return Check("tool", None, "B2 was not sent")
    called = ", ".join(b2.record.tools_called) or "none"
    return Check("tool", added_name in b2.record.tools_called, f"B2 called: {called} (the added tool is {added_name})")


def _turn_three_check(b2: ProbeStep | None, b3: ProbeStep | None) -> Check:
    if b2 is None or b3 is None:
        return Check("turn three", None, "B3 was not sent")
    needed = b2.reads + 0.8 * b2.writes
    detail = (
        f"B3 read {b3.reads} (at least {needed:.0f}: B2's reads plus 80% of what B2 wrote) and wrote {b3.writes} "
        f"(at most {PROBE_B3_WRITE_CEILING})"
    )
    return Check("turn three", b3.reads >= needed and b3.writes <= PROBE_B3_WRITE_CEILING, detail)


def _deferred_breakpoint_finding(counts: list[ProbeCount]) -> tuple[bool | None, str]:
    """What the free count of B with a deferred tool moved last says about a breakpoint on a deferred tool: True
    when the API rejected it (with its message), False when it was accepted, None when there is no such count."""
    counted = next((c for c in counts if c.label == "b-reordered"), None)
    if counted is None:
        return None, ""
    return (counted.tokens is None), counted.error


def _layout_check(b1: ProbeStep | None, b2: ProbeStep | None, counts: list[ProbeCount]) -> Check:
    """Is the tools breakpoint, where registry order puts it (B), accepted and read back by the next request? Said
    along with it: whether a breakpoint on a deferred tool is possible at all (the free count of B with a
    deferred tool last), because slice 7 has to know where the breakpoint may sit."""
    if b1 is None or b2 is None:
        return Check("layout", None, "B1 or B2 was not sent")
    kind = "deferred" if b1.cache_control_deferred else "core"
    main = (
        f"breakpoint on the {kind} tool {b1.cache_control_on} (tool {b1.cache_control_index + 1} of "
        f"{b1.tools_declared}): B1 wrote {b1.writes}, B2 read {b2.reads}"
    )
    if not (b1.writes > 0 and _prefix_read(b1, b2)):
        return Check("layout", False, f"{main}: not read back")
    rejected, error = _deferred_breakpoint_finding(counts)
    if rejected:
        finding = (
            f"a breakpoint on a deferred tool is rejected: {error}; the tools breakpoint has to sit on the "
            "last NON-deferred tool"
        )
    else:
        finding = "a breakpoint on a deferred tool was not exercised by any request"
    return Check("layout", True, f"{main}, read back; {finding}")


def _control_check(c1: ProbeStep | None, c2: ProbeStep | None) -> Check:
    if c1 is None or c2 is None:
        return Check("control", None, "C1 or C2 was not sent")
    rewritten, dropped = not _prefix_read(c1, c2), c2.record.thinking_dropped
    detail = (
        f"after the tools[] edit C2 read {c2.reads} of C1's {c1.prompt_tokens}, wrote {c2.writes}, {dropped} dropped"
    )
    return Check("control", rewritten or dropped > 0, detail)


def _drop_channel_check(c2: ProbeStep | None) -> Check:
    if c2 is None:
        return Check("drop channel", None, "the control was not sent", decisive=False)
    dropped = c2.record.thinking_dropped
    detail = f"the control reported {dropped} dropped thinking block(s) through the streamed reply"
    return Check("drop channel", dropped > 0, detail, decisive=False)


def _deferral_count_check(counts: list[ProbeCount], b1: ProbeStep | None) -> Check:
    name, counted = "count models deferral", _tokens(counts, "b")
    if counted is None or b1 is None:
        return Check(name, None, "the free count of B or B1 is missing", decisive=False)
    close = abs(counted - b1.prompt_tokens) <= 0.02 * b1.prompt_tokens
    return Check(name, close, f"count(B) {counted} against B1 billed {b1.prompt_tokens}", decisive=False)


def _reordering_check(counts: list[ProbeCount]) -> Check:
    name, plain, moved = "reordering", _tokens(counts, "b"), _tokens(counts, "b-reordered")
    if plain is None or moved is None:
        return Check(
            name, None, "nothing to compare: the free count of B or of B reordered gave no number", decisive=False
        )
    return Check(name, plain == moved, f"count(B) {plain}, with a deferred tool moved last {moved}", decisive=False)


def evaluate(counts: list[ProbeCount], steps: list[ProbeStep], added_name: str) -> list[Check]:
    """The probe's verdicts from the numbers it measured (pure: nothing is sent)."""
    s = {step.label: step for step in steps}
    return [
        _billing_check(counts, s.get("b1")),
        _reads_check(s.get("b1"), s.get("b2")),
        _drops_check(s.get("b2"), s.get("b3"), s.get("c2")),
        _tool_check(s.get("b2"), added_name),
        _turn_three_check(s.get("b2"), s.get("b3")),
        _layout_check(s.get("b1"), s.get("b2"), counts),
        _control_check(s.get("c1"), s.get("c2")),
        _drop_channel_check(s.get("c2")),
        _deferral_count_check(counts, s.get("b1")),
        _reordering_check(counts),
    ]


def deferred(schemas: list[dict[str, Any]], core_names: Sequence[str]) -> list[dict[str, Any]]:
    """`schemas` with `defer_loading` on every tool that is not core: declared once, in registry order, but kept
    out of the model's context until a `tool_addition` surfaces it."""
    core = set(core_names)
    return [t if t["name"] in core else {**t, "defer_loading": True} for t in schemas]


def deferred_last(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`tools` with the last deferred tool moved to the end, so the tools breakpoint (always on the last declared
    tool) sits on a deferred tool. Nothing moves when the last tool is already deferred."""
    for index in range(len(tools) - 1, -1, -1):
        if tools[index].get("defer_loading"):
            return [*tools[:index], *tools[index + 1 :], tools[index]]
    return tools


def tool_addition(names: Sequence[str]) -> dict[str, Any]:
    """The system message that surfaces already-declared deferred tools, one block per tool, by reference."""
    return {
        "role": "system",
        "content": [{"type": "tool_addition", "tool": {"type": "tool_reference", "name": n}} for n in names],
    }


def nonce_first_core(schemas: list[dict[str, Any]], nonce: str, core_names: Sequence[str]) -> list[dict[str, Any]]:
    """`schemas` with the run's marker on the first CORE tool's description. A deferred tool may not be part of
    the cache key, so the marker has to sit on a tool that is always declared in full."""
    core = set(core_names)
    for index, tool in enumerate(schemas):
        if tool["name"] in core:
            marked = {**tool, "description": (tool.get("description") or "") + _nonce_suffix(nonce)}
            return [*schemas[:index], marked, *schemas[index + 1 :]]
    return schemas


def _user_turn(content: str) -> dict[str, Any]:
    return {"role": "user", "content": content}


def _replayed(provider: AnthropicCompatibleProvider, message: Any) -> dict[str, Any]:
    """The API's reply as the next request sends it back: Pincer's own stored form of every block (thinking and its
    signature included), which is what a real conversation replays."""
    return {"role": "assistant", "content": provider._parse_response(message).raw}


def _probe_kwargs(
    provider: AnthropicCompatibleProvider,
    history: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    system: str,
    betas: Sequence[str],
) -> dict[str, Any]:
    """The request Pincer would send (thinking, breakpoints and caching as `_build_kwargs` sets them), with the
    history, the thinking binding and the betas the probe needs. `_build_kwargs` and `_call_with_retry` are
    private, but they are the one place Pincer's request is made and `complete()` would swallow the beta
    rejection the probe has to record; a test pins their signatures so a rename breaks loudly."""
    kwargs = provider._build_kwargs(
        [LLMMessage(role=MessageRole.USER, content=PROBE_TURN1)],
        tools,
        BASELINE_MODEL,
        PROBE_MAX_TOKENS,
        system,
        reasoning_effort=PROBE_EFFORT,
    )
    kwargs["messages"] = history
    # drops are what the probe reads, so the API must report them (a strict-binding setting would answer 400)
    kwargs["thinking"] = {
        **kwargs.get("thinking", {"type": "adaptive"}),
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    kwargs["betas"] = list(dict.fromkeys([*kwargs.get("betas", []), BINDING_BETA, *betas]))
    return kwargs


def _shape_checks(counts: list[ProbeCount]) -> list[Check]:
    """What the free counts say about the block shapes: the header the probe sends takes the addition, the older
    one may too, an addition naming an undeclared tool is refused (or this check cannot fail), and whether
    `defer_loading` needs a beta at all."""
    by_label = {c.label: c for c in counts}

    def outcome(label: str) -> tuple[bool, str]:
        counted = by_label[label]
        return counted.tokens is not None, (
            f"counted {counted.tokens} tokens" if counted.tokens is not None else counted.error
        )

    inline, older = outcome("b-turn2-addition"), outcome("b-turn2-addition-old-header")
    undeclared, bare = outcome("b-turn2-undeclared"), outcome("b-no-beta")
    return [
        Check("inline header", inline[0], f"{PROBE_BETA}, a tool_addition by reference: {inline[1]}"),
        Check("older header", older[0], f"{PROBE_BETA_OLD}, the same addition: {older[1]}", decisive=False),
        Check(
            "undeclared refused",
            not undeclared[0],
            f"an addition naming a tool that was never declared: {undeclared[1]}",
        ),
        Check("no beta", bare[0], f"defer_loading tools with no beta header: {bare[1]}", decisive=False),
    ]


def _tool_shape(tool: dict[str, Any]) -> dict[str, Any]:
    """A tool entry as sent, without its text: the keys it has and the sizes of the long values."""
    return {
        k: (
            f"<{len(v)} chars>"
            if k == "description"
            else f"<keys: {', '.join(sorted(v))}>"
            if k == "input_schema"
            else v
        )
        for k, v in tool.items()
    }


def _shapes(
    provider: AnthropicCompatibleProvider, system: str, tools_b: list[dict[str, Any]], added_name: str
) -> dict[str, Any]:
    """The exact block shapes of the deferred conversation (B1), recorded so slice 7 builds the same ones."""
    sent = _probe_kwargs(provider, [_user_turn(PROBE_TURN1)], tools_b, system, (PROBE_BETA,))
    first_deferred = next((t for t in sent["tools"] if t.get("defer_loading")), None)
    marked = next((t for t in sent["tools"] if "cache_control" in t), None)
    return {
        "deferred_tool": _tool_shape(first_deferred) if first_deferred else None,
        "tool_with_breakpoint": _tool_shape(marked) if marked else None,
        "tool_addition_message": tool_addition([added_name]),
        "system_block": {k: v for k, v in sent["system"][-1].items() if k != "text"},
        "top_level_cache_control": sent.get("cache_control"),
        "thinking": sent["thinking"],
        "betas": sent["betas"],
    }


def _registry_problem(
    schemas: list[dict[str, Any]], core: Sequence[str], added_name: str, nonces: Sequence[str]
) -> str:
    """Why this registry or these nonces cannot make a probe, or "": checked before anything is sent."""
    names = {t["name"] for t in schemas}
    if not names - set(core):
        return "nothing to defer: every registered tool is a core tool, so deferral has no effect to measure"
    if added_name not in names:
        return f"the tool to add, {added_name!r}, is not registered"
    if added_name in core:
        return f"the tool to add, {added_name!r}, is a core tool: it is never deferred, so it is never added"
    if len(set(nonces)) != len(nonces) or len({len(n) for n in nonces}) != 1:
        return "the nonces must all differ and have the same length (same tokens, different cache keys)"
    return ""


def _api_error(error: anthropic.APIStatusError) -> str:
    """The API's refusal as it said it: the status and the error's own message (the SDK's `message` wraps the whole
    body in "Error code: ... - {...}")."""
    return f"HTTP {error.status_code}: {anthropic_error_field(error, 'message') or error.message}"


class _StopProbe(Exception):
    """The probe cannot go on; `Probe` says why."""


def _step_problem(step: ProbeStep, *, starts: bool) -> str:
    """Why a request voids the run, or "". `starts` marks the first request of an arm (B1, C1), which has to be a
    cold write for its numbers to mean anything and to return a thinking block for the next request to keep or
    drop."""
    if step.record.stop_reason == STOP_REASON_MAX_TOKENS:
        return (
            f"{step.label} hit max_tokens ({PROBE_MAX_TOKENS}): a truncated reply says nothing about "
            "stability, so the run is void"
        )
    if starts and (step.reads != 0 or step.writes == 0):
        return f"{step.label} was not a cold start: it wrote {step.writes} tokens and read {step.reads}"
    if starts and step.thinking_blocks == 0:
        return f"{step.label} returned no thinking block: there is nothing for the next request to keep or drop"
    return ""


def _probe_step(label: str, turn: int, call: CapturedCall, prices: PriceTable) -> ProbeStep:
    message, tools = call.message, call.kwargs.get("tools") or []
    breakpoint_tool = next((t for t in tools if "cache_control" in t), None)
    return ProbeStep(
        label=label,
        record=_record(turn, call, "anthropic", prices),
        transformations=_input_transformations(message),
        thinking_blocks=sum(1 for b in message.content if b.type in ("thinking", "redacted_thinking")),
        betas=tuple(call.kwargs.get("betas") or ()),
        tools_deferred=sum(1 for t in tools if t.get("defer_loading")),
        cache_control_on=breakpoint_tool["name"] if breakpoint_tool else "-",
        cache_control_deferred=bool(breakpoint_tool and breakpoint_tool.get("defer_loading")),
        tools_declared=len(tools),
        cache_control_index=tools.index(breakpoint_tool) if breakpoint_tool else -1,
        thinking=dict(call.kwargs.get("thinking") or {}),
    )


async def _probe_counts(
    provider: AnthropicCompatibleProvider,
    system: str,
    tools_a: list[dict[str, Any]],
    tools_b: list[dict[str, Any]],
    core: Sequence[str],
    added_name: str,
    gate: RequestGate,
) -> list[ProbeCount]:
    """The nine free token counts, in `PROBE_COUNT_LABELS` order: the first request with every tool declared
    normally (A), deferred (B) and with only the core list; the second turn's body without and with the
    addition, and the addition under the older header; an addition naming an undeclared tool (the API must
    refuse it, or the free check cannot fail); B without any beta; B with a deferred tool moved last (reordering must
    not change the count). A refusal is recorded verbatim, not raised."""
    first, second = _user_turn(PROBE_TURN1), _user_turn(PROBE_TURN2)
    stub = {"role": "assistant", "content": PROBE_STUB_REPLY}
    turn2 = [first, stub, second]
    core_only = [t for t in tools_a if t["name"] in set(core)]
    shapes: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]], tuple[str, ...]]] = {
        "a": ([first], tools_a, ()),
        "b": ([first], tools_b, (PROBE_BETA,)),
        "core-only": ([first], core_only, ()),
        "b-turn2-plain": (turn2, tools_b, (PROBE_BETA,)),
        "b-turn2-addition": ([*turn2, tool_addition([added_name])], tools_b, (PROBE_BETA,)),
        "b-turn2-addition-old-header": ([*turn2, tool_addition([added_name])], tools_b, (PROBE_BETA_OLD,)),
        "b-turn2-undeclared": ([*turn2, tool_addition([PROBE_UNDECLARED_TOOL])], tools_b, (PROBE_BETA,)),
        "b-no-beta": ([first], tools_b, ()),
        "b-reordered": ([first], deferred_last(tools_b), (PROBE_BETA,)),
    }
    counts = []
    for label in PROBE_COUNT_LABELS:
        history, tools, betas = shapes[label]
        sent = _probe_kwargs(provider, history, tools, system, betas)
        if label == "b-reordered":
            # Pincer's request puts the tools breakpoint on the last tool that is not deferred, so this control puts
            # it on the deferred tool by hand: it is there to show that the API refuses one
            last = sent["tools"][-1]
            sent["tools"] = [*sent["tools"][:-1], {**last, "cache_control": dict(sent["system"][-1]["cache_control"])}]
        body = {"model": sent["model"], "messages": sent["messages"], "system": sent["system"], "tools": sent["tools"]}
        gate.admit()
        try:
            if betas:
                counted = await provider._client.beta.messages.count_tokens(betas=list(betas), **body)
            else:
                counted = await provider._client.messages.count_tokens(**body)
        except anthropic.APIStatusError as e:
            counts.append(ProbeCount(label, None, _api_error(e)))
        else:
            counts.append(ProbeCount(label, int(counted.input_tokens)))
    return counts


async def run_probe(
    provider: AnthropicCompatibleProvider,
    schemas: list[dict[str, Any]],
    system: str,
    core_names: Sequence[str],
    added_name: str,
    *,
    gate: RequestGate,
    nonce: str,
    control_nonce: str,
    prices: PriceTable,
    emit: Callable[[str], object] = print,
    counts_only: bool = False,
    shape_gate: bool = True,
) -> Probe:
    """The five paid requests: B1-B3 one conversation with every non-core tool deferred (turn two surfaces
    `added_name`), C1-C2 the control that edits tools[] instead."""
    probe = Probe()
    core = tuple(core_names)
    if problem := _registry_problem(schemas, core, added_name, (nonce, control_nonce)):
        probe.invalid = problem
        return probe
    tools_a = nonce_first_core(schemas, nonce, core)
    tools_b = deferred(tools_a, core)
    probe.counts = await _probe_counts(provider, system, tools_a, tools_b, core, added_name, gate)
    probe.shapes = _shapes(provider, system, tools_b, added_name)
    probe.shape_checks = _shape_checks(probe.counts)
    shapes = {c.name: c for c in probe.shape_checks}
    if shapes["undeclared refused"].passed is False:
        probe.invalid = (
            "the free shape check cannot fail: the token counter accepted an addition naming a tool that was never "
            "declared, so its acceptance of the real addition proves nothing"
        )
    elif shapes["inline header"].passed is False and (counts_only or shape_gate):
        probe.rejected = (
            f"count b-turn2-addition: {next(c.error for c in probe.counts if c.label == 'b-turn2-addition')}"
        )
    if probe.invalid or probe.rejected or counts_only:
        probe.checks = probe.shape_checks
        return probe
    control_list = [t for t in nonce_first_core(schemas, control_nonce, core) if t["name"] in set(core)]
    added = next(t for t in schemas if t["name"] == added_name)
    first, second = _user_turn(PROBE_TURN1), _user_turn(PROBE_TURN2)
    addition = tool_addition([added_name])

    with capture_requests(gate, "anthropic", prices) as calls, rate_limit_retries(False):

        async def send(
            label: str,
            history: list[dict[str, Any]],
            tools: list[dict[str, Any]],
            betas: Sequence[str],
            *,
            starts: bool,
        ) -> Any:
            """One paid request, stopping the whole run (never retrying) when it cannot be trusted or went wrong."""
            try:
                await provider._call_with_retry(_probe_kwargs(provider, history, tools, system, betas))
            except LiveLimitReached as e:
                probe.refused = str(e)
                raise _StopProbe from e
            except anthropic.APIStatusError as e:  # recorded as the API said it; nothing is learned or retried
                probe.rejected = f"{label}: {_api_error(e)}"
                raise _StopProbe from e
            except (anthropic.APIError, LLMError) as e:
                probe.error = f"{label}: {type(e).__name__}: {e}"
                raise _StopProbe from e
            probe.steps.append(_probe_step(label, len(probe.steps) + 1, calls[-1], prices))
            emit(f"{label}: done")
            if problem := _step_problem(probe.steps[-1], starts=starts):
                probe.invalid = problem
                raise _StopProbe
            return calls[-1].message

        try:
            reply = await send("b1", [first], tools_b, (PROBE_BETA,), starts=True)
            every = _tokens(probe.counts, "a")
            if every is not None and probe.steps[-1].prompt_tokens >= PROBE_NO_SAVING_SHARE * every:
                probe.aborted = (
                    f"B1 was billed {probe.steps[-1].prompt_tokens} tokens against {every} counted for every tool "
                    "declared: deferral saved nothing, so the rest of the probe could not change the answer"
                )
                raise _StopProbe
            conversation = [first, _replayed(provider, reply), second, addition]
            reply = await send("b2", conversation, tools_b, (PROBE_BETA,), starts=False)
            call_id = next((b.id for b in reply.content if b.type == "tool_use"), None)
            if call_id is not None:  # without a tool call there is no turn three to send
                result = {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": call_id, "content": PROBE_CANNED_RESULT}],
                }
                await send(
                    "b3", [*conversation, _replayed(provider, reply), result], tools_b, (PROBE_BETA,), starts=False
                )
            reply = await send("c1", [first], control_list, (), starts=True)
            await send("c2", [first, _replayed(provider, reply), second], [*control_list, added], (), starts=False)
            if _control_check(probe.step("c1"), probe.step("c2")).passed is False:
                probe.invalid = (
                    "the control could not have failed: editing tools[] left the prefix read and dropped no "
                    "thinking, so the probe cannot be trusted to notice a cache write or a dropped block"
                )
                raise _StopProbe
        except _StopProbe:
            pass
    probe.checks = evaluate(probe.counts, probe.steps, added_name)
    return probe


def _check_line(check: Check) -> str:
    tag = {True: "PASS", False: "FAIL", None: "UNDECIDED"}[check.passed]
    note = "" if check.decisive else " (informational)"
    return f"  {tag}  {check.name}: {check.detail}{note}"


def render_probe(probe: Probe, meta: dict[str, Any]) -> list[str]:
    """What a probe prints: its identity, the free counts, each paid request, where the breakpoint sat, the checks
    and the verdict. The system prompt text is never printed."""
    src = meta["source"]
    lines = [
        f"deferred-tools probe: {meta['model']} effort={meta['effort']} thinking={meta['thinking']} "
        f"nonce={meta['nonce']} control nonce={meta['control_nonce']}",
        f"source: HEAD {src['head']}, base {src['base']}, src/lock/config identical to base: "
        f"{'yes' if src['src_identical'] else 'NO'}",
    ]
    for counted in probe.counts:
        lines.append(
            f"count {counted.label}: {counted.tokens} tokens"
            if counted.tokens is not None
            else f"count {counted.label}: REFUSED  {counted.error}"
        )
    every = _tokens(probe.counts, "a")
    if every is not None:
        gap = every - PROBE_BASELINE_PROMPT
        flag = "  DIFFERS by more than 1%" if abs(gap) > PROBE_BASELINE_TOLERANCE * PROBE_BASELINE_PROMPT else ""
        lines.append(
            f"count(A) {every} against slice 1's billed request 1 of {PROBE_BASELINE_PROMPT} (its turn-1 message "
            f"differs by a few tokens): {gap:+d} ({gap / PROBE_BASELINE_PROMPT:+.2%}){flag}"
        )
    lines += [_check_line(c) for c in probe.shape_checks if probe.checks is not probe.shape_checks]
    for step in probe.steps:
        u = step.record.usage
        lines.append(
            f"{step.label}: prompt={step.prompt_tokens} input={u.input_tokens} write5m={u.cache_write_5m_tokens} "
            f"write1h={u.cache_write_1h_tokens} read={u.cache_read_tokens} out={u.output_tokens} "
            f"cost=${step.record.cost_usd:.6f} stop={step.record.stop_reason} dropped={step.record.thinking_dropped} "
            f"thinking_blocks={step.thinking_blocks} tools: {', '.join(step.record.tools_called) or '-'} "
            f"betas: {', '.join(step.betas)}"
        )
        if step.transformations:
            lines.append(f"  {step.label} input_transformations: {json.dumps(step.transformations)}")
    if (first := next((s for s in probe.steps if s.label == "b1"), None)) is not None:
        kind = "a deferred tool" if first.cache_control_deferred else "a core tool"
        lines.append(
            f"layout: cache_control on {first.cache_control_on} ({kind}), tool {first.cache_control_index + 1} of "
            f"{first.tools_declared} declared, {first.tools_deferred} of them deferred"
        )
    rejected, error = _deferred_breakpoint_finding(probe.counts)
    if rejected:
        lines.append(f"finding: a breakpoint on a deferred tool is rejected: {error}")
    lines += [_check_line(c) for c in probe.checks]
    for name, reason in (
        ("INVALID", probe.invalid),
        ("REJECTED", probe.rejected),
        ("ERROR", probe.error),
        ("REFUSED", probe.refused),
        ("ABORTED", probe.aborted),
    ):
        if reason:
            lines.append(f"{name}: {reason}")
    cost = sum(s.record.cost_usd for s in probe.steps)
    lines.append(f"paid requests: {len(probe.steps)}, total ${cost:.6f}")
    lines.append(f"verdict: {probe.verdict}")
    return lines


def _findings(probe: Probe) -> dict[str, Any]:
    """What the probe learned beyond its checks, for slice 7: whether a breakpoint on a deferred tool is allowed."""
    rejected, error = _deferred_breakpoint_finding(probe.counts)
    return {
        "breakpoint_on_deferred_tool": {"rejected": bool(rejected), "error": error if rejected else ""},
        "slice_7": (
            "the tools cache breakpoint must sit on the last non-deferred tool: the API rejects cache_control on a "
            "deferred tool, and the system prompt's breakpoint after the tools still covers tools and system together"
            if rejected
            else ""
        ),
    }


def save_probe(probe: Probe, meta: dict[str, Any], out_dir: Path, settings: Settings) -> Path:
    """The run as JSON under `out_dir`: raw API usage and raw input_transformations, the layout and block shapes,
    every count and check. No prompt text (sizes and hashes only), and no key in an API error text."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"probe-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    first = next((s for s in probe.steps if s.label == "b1"), None)
    by_label = {c.label: c for c in probe.counts}
    document = {
        "meta": meta,
        "verdict": probe.verdict,
        "invalid": probe.invalid,
        "rejected": probe.rejected,
        "error": probe.error,
        "refused": probe.refused,
        "aborted": probe.aborted,
        "counts": [asdict(c) for c in probe.counts],
        "headers": {
            "sent": list(first.betas) if first else [],
            "inline_accepted_by_free_count": bool(by_label) and by_label["b-turn2-addition"].tokens is not None,
            "older_accepted_by_free_count": bool(by_label)
            and by_label["b-turn2-addition-old-header"].tokens is not None,
        },
        "layout": {
            "cache_control_on": first.cache_control_on,
            "cache_control_index": first.cache_control_index,
            "tools_declared": first.tools_declared,
            "tools_deferred": first.tools_deferred,
            "on_a_deferred_tool": first.cache_control_deferred,
        }
        if first
        else None,
        "shapes": probe.shapes,
        "findings": _findings(probe),
        "shape_checks": [asdict(c) for c in probe.shape_checks],
        "checks": [asdict(c) for c in probe.checks],
        "steps": [asdict(s) for s in probe.steps],
        "total_cost": sum(s.record.cost_usd for s in probe.steps),
    }
    path.write_text(redact(json.dumps(document, indent=2), settings))
    return path


def probe_plan(settings: Settings, *, counts_only: bool = False) -> list[PlannedRequest]:
    """Every request a probe sends, in order: the five paid requests (none with `counts_only`), then the free counts."""
    target = f"{settings.default_provider}:{BASELINE_MODEL}"
    effort, thinking = PROBE_EFFORT, settings.thinking or "-"

    def request(label: str, kind: str, max_tokens: int) -> PlannedRequest:
        return PlannedRequest(
            target, f"deferred-probe/{label}", BASELINE_MODEL, max_tokens, effort, thinking, False, kind
        )

    paid = [] if counts_only else [request(label, "messages", PROBE_MAX_TOKENS) for label in PROBE_PAID_LABELS]
    return [*paid, *[request(f"count-{label}", "count_tokens", 0) for label in PROBE_COUNT_LABELS]]


def _probe_main(
    args: argparse.Namespace, settings: Settings, build: BuildFn, build_core: Any, out_dir: Path | None
) -> int:
    if problems := baseline_target_problems(settings):
        for problem in problems:
            print(f"  FAIL  probe target: {problem}")
        return 1
    planned = probe_plan(settings, counts_only=args.count_only)
    footer = (
        f"{len(planned)} requests ({len(PROBE_COUNT_LABELS)} free token counts; bound: {MAX_LIVE_REQUESTS} requests); "
        f"live stop at {len(planned) + PROBE_SLACK_REQUESTS} requests or ${PROBE_MAX_COST_USD:.2f}"
    )
    if args.dry_run:
        for request in planned:
            print(redact(_plan_line(request), settings))
        print(f"\n{footer}; nothing was sent")
        return 2 if len(planned) > MAX_LIVE_REQUESTS else 0
    if len(planned) > MAX_LIVE_REQUESTS:
        print(f"Refusing to run: {footer}. Nothing was sent.", file=sys.stderr)
        return 2
    assert out_dir is not None  # `_baseline_out_dir` requires it for a live run
    if (problem := scratch_database_problem(settings, out_dir)) is not None:
        print(f"  FAIL  database: {problem}")
        return 1
    return asyncio.run(_probe_live(args, settings, build, build_core, out_dir, len(planned)))


async def _probe_live(
    args: argparse.Namespace, settings: Settings, build: BuildFn, build_core: Any, out_dir: Path, planned: int
) -> int:
    core = await build_core(settings, out_dir)
    try:
        schemas = core.tools.get_schemas()
        census = await registry_census(core.tools, core.mcp_manager, core.agent.tool_selector)
        # private, like `_build_kwargs`: the whole-registry prompt is what deferred mode sends (tool_names=None)
        system = await core.agent._build_system_prompt(PROBE_USER)
    finally:
        await core.close()  # only the registry and the prompt were needed; no MCP server runs during the probe
    core_names = set(census.always_included)
    added = next(
        (t["name"] for t in schemas if t["name"].startswith(PROBE_ADDED_PREFIX) and t["name"] not in core_names), None
    )
    if added is None:
        print(f"  FAIL  no deferred tool starts with {PROBE_ADDED_PREFIX!r}, so turn two has nothing to add")
        return 1
    provider = build(settings, "anthropic", BASELINE_MODEL)
    nonce, control_nonce = secrets.token_hex(8), secrets.token_hex(8)
    try:
        probe = await run_probe(
            provider,
            schemas,
            system,
            census.always_included,
            added,
            gate=RequestGate(planned + PROBE_SLACK_REQUESTS, PROBE_MAX_COST_USD),
            nonce=nonce,
            control_nonce=control_nonce,
            prices=load_price_table(),
            emit=lambda line: print(redact(line, settings)),
            counts_only=args.count_only,
            shape_gate=not args.no_shape_gate,
        )
    finally:
        await provider.close()
    meta = {
        "model": BASELINE_MODEL,
        "effort": PROBE_EFFORT,
        "thinking": settings.thinking or "-",
        "nonce": nonce,
        "control_nonce": control_nonce,
        "max_tokens": PROBE_MAX_TOKENS,
        "count_only": args.count_only,
        "added_tool": added,
        "source": source_state(Path(__file__).resolve().parents[1]),
    }
    for line in render_probe(probe, meta):
        print(redact(line, settings))
    print(f"saved: {save_probe(probe, meta, out_dir, settings)}")
    return probe.exit_code


def _target_spec(ap: argparse.ArgumentParser, flag: str, spec: str) -> tuple[str, str]:
    provider_name, sep, model = spec.partition(":")
    if not sep or not provider_name or not model:
        ap.error(f"{flag} wants PROVIDER:MODEL, got {spec!r}")
    return provider_name, model


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    build: BuildFn = make_provider,
    build_core: Any = None,
) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--model",
        action="append",
        default=[],
        metavar="PROVIDER:MODEL",
        help="model for the basic checks, repeatable (default: the models configured in .env)",
    )
    ap.add_argument(
        "--voice-model",
        metavar="PROVIDER:MODEL",
        help="model for the voice checks (default: the configured voice turn model)",
    )
    ap.add_argument(
        "--switch-model",
        metavar="PROVIDER:MODEL",
        help="a second model on the same deployment for the model-switch check (skipped without it)",
    )
    ap.add_argument(
        "--openai-model",
        action="append",
        default=[],
        metavar="PROVIDER:MODEL",
        help="OpenAI-wire model for the reasoning_effort checks, repeatable (skipped without it)",
    )
    ap.add_argument("--dry-run", action="store_true", help="print every request a run would send, and send nothing")
    ap.add_argument(
        "--cost-baseline",
        action="store_true",
        help=f"live: a 5-turn conversation through the real agent on {BASELINE_MODEL}, from a cold cache, with the "
        "tools / system prompt token split (needs --out-dir)",
    )
    ap.add_argument(
        "--census",
        action="store_true",
        help="with the cost baseline's setup, no API call: start the MCP servers and list what the registry holds",
    )
    ap.add_argument(
        "--deferred-probe",
        action="store_true",
        help=f"live: do deferred tool definitions cost tokens, and does adding a tool mid-conversation keep the prompt "
        f"cache and the thinking, on {BASELINE_MODEL} (needs --out-dir)",
    )
    ap.add_argument(
        "--count-only", action="store_true", help="with --deferred-probe: only the free token counts, nothing paid"
    )
    ap.add_argument(
        "--no-shape-gate",
        action="store_true",
        help="with --deferred-probe: send the paid requests even if the free count refused the addition's shape",
    )
    ap.add_argument(
        "--out-dir", metavar="DIR", help="absolute scratch directory for --cost-baseline / --census / --deferred-probe"
    )
    ap.add_argument(
        "--check",
        action="append",
        default=[],
        choices=CHECK_NAMES,
        metavar="NAME",
        help=f"run only this check, repeatable: {', '.join(CHECK_NAMES)}",
    )
    args = ap.parse_args(argv)

    if (args.count_only or args.no_shape_gate) and not args.deferred_probe:
        ap.error("--count-only and --no-shape-gate go with --deferred-probe")
    if args.deferred_probe and (args.cost_baseline or args.census):
        ap.error("--deferred-probe is a measurement of its own: not together with --cost-baseline or --census")
    out_dir = _baseline_out_dir(ap, args)
    if out_dir is not None:
        isolate_environment(out_dir)  # before Settings reads the environment
    settings = settings or Settings()  # type: ignore[call-arg]
    if args.deferred_probe:
        return _probe_main(args, settings, build, build_core or build_real_core, out_dir)
    if args.cost_baseline or args.census:
        return _baseline_main(args, settings, build_core or build_real_core, out_dir)
    targets = [_target_spec(ap, "--model", spec) for spec in args.model] or default_targets(settings)
    voice: tuple[str, str] | None = (
        _target_spec(ap, "--voice-model", args.voice_model) if args.voice_model else voice_target(settings)
    )
    switch = _target_spec(ap, "--switch-model", args.switch_model) if args.switch_model else None
    openai = [_target_spec(ap, "--openai-model", spec) for spec in args.openai_model]

    if not targets and not args.voice_model:
        print("Nothing to test: no provider key configured, or pass --model PROVIDER:MODEL", file=sys.stderr)
        return 1

    only = frozenset(args.check)
    setup_failures = 0
    collision = voice_collision(settings, voice[0]) if voice else None
    if collision is not None:
        print(redact(f"  FAIL  voice target: {collision}", settings))
        voice, setup_failures = None, 1
    planned = asyncio.run(plan_requests(settings, targets, voice=voice, switch=switch, openai=openai, only=only))
    footer = (
        f"{len(planned)} requests, largest max_tokens {max((r.max_tokens for r in planned), default=0)}; "
        f"cache check tools prefix ~{CACHE_PREFIX_TOKENS} tokens per request (bound: {MAX_LIVE_REQUESTS} requests)"
    )
    if args.dry_run:
        for request in planned:
            print(redact(_plan_line(request), settings))
        print(f"\n{footer}; nothing was sent")
        return 2 if len(planned) > MAX_LIVE_REQUESTS else min(setup_failures, 1)
    if len(planned) > MAX_LIVE_REQUESTS:
        print(f"Refusing to run: {footer}. Narrow it with --model or --check.", file=sys.stderr)
        return 2

    failures = setup_failures + asyncio.run(
        run(settings, targets, voice=voice, switch=switch, openai=openai, only=only, build=build)
    )
    print(f"\n{failures} check(s) failed" if failures else "\nAll checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
