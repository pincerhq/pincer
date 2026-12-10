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

Then, for the final measurement of that work (slice 11): `--cost-baseline --compare BASELINE.json [--turns N]` runs the
five-turn conversation on the finished branch and judges it against the baseline's JSON (first request at a
quarter of its cost or less, the five turns at half or less, the right tool after the topic change, no thinking
block dropped, the cached prefix kept); `--selection-check` (free) says whether the tool index is ready and the
topic-change turn would be offered its tool; `--compaction-pair` runs a deferred conversation, a server compaction
and the request after it, which carries our re-surfacing addition (does the API accept it beside the block's own
`tool_changes`?); `--rejection-probe` records Anthropic's own wording of six refusals about tool changes; the
OpenAI-wire check `openai-cache-key-order` asks whether the prompt cache cares about the order of a body's keys;
`--cache-probe` asks, in three chains of two requests (usage only), whether a tool addition is read back from the
prompt cache when an assistant reply follows it: R1's shape, a control without the new trailing addition, and one
explicit cache marker on the last block of the first addition. Every
request of a baseline or probe saves its layout (roles, block types, cache markers; no text) in the JSON.
The default run prints what its Anthropic requests cost and stops at SMOKE_MAX_COST_USD.

These are real, paid API calls. --dry-run prints every request first (model,
max_tokens, the effort and thinking sent) and sends nothing, not even a free token count: it works offline.
Only `--cache-probe --dry-run --count-prompts` asks the API's free token counter for each prompt (key and network
needed, nothing billed). A run above MAX_LIVE_REQUESTS is refused.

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

    # the final measurement on the finished branch (see the paragraph above)
    uv run python scripts/smoke_llm.py --cost-baseline --compare /abs/baseline.json --dry-run
    uv run python scripts/smoke_llm.py --selection-check --out-dir /abs/scratch/dir
    PINCER_REASONING_EFFORT=high PINCER_COMPACT_AT_TOKENS=2000 PINCER_COMPACT_TO_TOKENS=1000 \\
        uv run python scripts/smoke_llm.py --compaction-pair --out-dir /abs/scratch/dir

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
import time
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import anthropic

from pincer.config import Settings, get_settings
from pincer.config.pricing import PriceTable, PricingError, TokenUsage, UnpricedModelError, load_price_table
from pincer.exceptions import LLMError
from pincer.llm.anthropic_common import (
    AnthropicCompatibleProvider,
    _compaction_counts,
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
    ToolPlan,
    rate_limit_retries,
)
from pincer.llm.capabilities import (
    _UNKNOWN_BETA,
    BINDING_BETA,
    TOOL_CHANGES_BETA,
    anthropic_error_field,
    endpoint_capabilities,
    reasoning_wire,
    unsupported_features,
)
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
# The cache check: one routing key for every request, and the pause before an identical repeat is asked again
OPENAI_CACHE_KEY = "pincer-smoke-cache-order"
OPENAI_CACHE_WAIT_S = 5.0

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
    "request-as-sent",
)
# The smallest tool the API accepts: counting it measures the fixed overhead of declaring any tool
BASELINE_FLOOR_TOOL = {
    "name": "noop",
    "description": "Do nothing.",
    "input_schema": {"type": "object", "properties": {}},
}
BASELINE_DEFAULT_RESULT = json.dumps({"note": "stubbed by the cost baseline; no tool was executed"})

# The value of PINCER_FALLBACK_PROVIDERS that parses to an empty list: an empty string is ignored by the settings
# (`env_ignore_empty`), so a failover set in a .env would still win over it, a comma parses to [] and the environment
# wins over the .env
NO_FAILOVER = ","

# How long a cache entry lives after its last read, by the lifetime setting
CACHE_TTL_SECONDS = {"5m": 300.0, "1h": 3600.0}

# ── One-topic weather benchmark: five turns about the weather in one city (`--script weather`) ──
# (text, tool-name prefix the turn may call). Every turn but the last may call a weather tool; the benchmark judges no
# target of D7, it reports what the conversation cost.
WEATHER_TURNS: tuple[tuple[str, str | None], ...] = (
    ("What is the weather in Kyiv right now?", "openweathermap__"),
    ("And what is the forecast for tomorrow?", "openweathermap__"),
    ("Will I need an umbrella this weekend?", "openweathermap__"),
    ("How does that compare with Lviv?", "openweathermap__"),
    ("Summarize it in one sentence.", None),
)
# The one answer a stubbed weather tool gives, a forecast included so that the follow-up turns can be answered from it.
# It names no city: a Lviv call gets the same answer as a Kyiv one, and nothing in it contradicts either.
WEATHER_CANNED_RESULT = json.dumps(
    {
        "temp_c": 4,
        "conditions": "light rain",
        "wind_ms": 3,
        "forecast": [
            {"day": "tomorrow", "temp_c": 6, "conditions": "cloudy"},
            {"day": "saturday", "temp_c": 3, "conditions": "rain"},
            {"day": "sunday", "temp_c": 2, "conditions": "snow showers"},
        ],
    }
)
# A ceiling on one reply of the weather benchmark: low enough that the worst-case admission of a request is a few
# cents, high enough for a thinking turn (replies of the earlier runs: 48 to 181 tokens). A reply that stops on it
# voids the run.
WEATHER_MAX_TOKENS = 3000
# Spend cap of a live weather run (`--max-cost` overrides it)
WEATHER_MAX_COST_USD = 0.12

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

# ── Final measurement (slice 11): the targets of D7 ──
# Request 1 may cost this share of the baseline's, and the five turns this share of its total
FINAL_FIRST_REQUEST_SHARE = 0.25
FINAL_TOTAL_SHARE = 0.5
# How long a final run waits for the tool index to be built before it gives up (free: no API request)
FINAL_WARMUP_SECONDS = 120.0
# Spend cap of a live run judged against the baseline (the lead's per-run cap; `--max-cost` overrides it)
FINAL_MAX_COST_USD = 0.15
# The baseline turn that changes topic (1-based)
TOPIC_CHANGE_TURN = 3

# ── Compaction pair (slice 11): a deferred conversation, a server compaction, the request after it ──
PAIR_MAX_COST_USD = 0.25
# Spend cap of the default smoke run's Anthropic requests (OpenAI-wire requests are not metered)
SMOKE_MAX_COST_USD = 0.25
# A ceiling on one reply, so that no single request of the pair (the summary, or a thinking turn) can cost more than
# max_tokens x the output price
PAIR_MAX_TOKENS = 6000
PAIR_EFFORT = "high"
# Compaction is due after any turn from this many prompt tokens (the setting's own floor is 1,000)
PAIR_COMPACT_AT_MAX = 5000
# The pair's three user turns: one that makes the model think, the topic change, and a closing question after the block
PAIR_TURNS = (PROBE_TURN1, PROBE_TURN2, "Thanks. Sum up this whole conversation in one sentence.")
PAIR_LABELS = ("turn-1", "turn-2", "turn-2-tool-result", "compaction", "turn-3")

# ── Rejection probe (slice 11): the wording of what the API refuses about tool changes ──
REJECT_MAX_COST_USD = 0.03
REJECT_LABELS = ("control", "defer-no-beta", "addition-no-beta", "unknown-beta", "other-model", "undeclared")
# A model that is not on the tool-changes allow-list, and a beta that does not exist
REJECT_OTHER_MODEL = "claude-sonnet-5"
REJECT_UNKNOWN_BETA = "inline-tools-2099-01-01"
REJECT_UNDECLARED_TOOL = "probe_never_declared"

# ── Cache-read probe (slice 11): is an addition read back when an assistant reply follows it? ──
CACHEPROBE_MAX_COST_USD = 0.14
# Tools the first turn surfaces (as R1's turn 1 did) and the second turn adds
CACHEPROBE_FIRST_TOOLS = 15
CACHEPROBE_NEXT_TOOLS = 7
CACHEPROBE_MAX_TOKENS = 600
CACHEPROBE_TURNS = ("Say hi in one short sentence.", "Now say bye in one short sentence.")
# The per-turn context block of a real user message: its date and time, about 380 characters, the same on every turn
CACHEPROBE_CONTEXT = (
    "[Current date and time]\nTuesday, 08 December 2026, 10:15 (Europe/Kyiv)\n"
    + "Context for this turn: today's date and time are given above; answer briefly and do not mention them. " * 4
)[:378] + "."
# The registry: 20 core tools (the last tool declared is core, as in production) and 30 deferred ones
CACHEPROBE_CORE_COUNT = 20
CACHEPROBE_TOOL_COUNT = 30
# The system prompt: this table, this many times (about 2,900 tokens; the real one is 3,900)
CACHEPROBE_SYSTEM_REPEATS = 2
CACHEPROBE_SYSTEM = "You are a terse assistant. Reference table: {facts}"
# The small prefix (`--cache-prefix small`): about 1,500 tokens of tools and system prompt instead of 9,700, so that a
# chain that has to write its own prefix costs cents. The prefix has to stay above the 1,024 tokens a cache entry needs.
CACHEPROBE_SMALL_CORE_COUNT = 4
CACHEPROBE_SMALL_CORE_REPEATS = 3
CACHEPROBE_SMALL_SYSTEM_CHARS = 2400
# The API allows at most this many explicit and automatic cache breakpoints in a request
CACHEPROBE_MAX_BREAKPOINTS = 4
# The chains: (name, what it tests, request parameters, how the user message is laid out, an explicit marker, and
# optionally the reply ceiling, default CACHEPROBE_MAX_TOKENS).
# Parameters: "r1" = adaptive thinking, effort medium, block binding (drop_block) and its beta, as R1's requests had;
# "plain" = none of them; "no-binding" = adaptive thinking and effort medium, without the binding and its beta;
# "off-low" = thinking "disabled" and effort low (what probe 1 asked for; with tools Pincer sends it as thinking
# between_tools); "between" = that thinking alone, "effort-low" = that effort alone.
# Layout: "two" = a context block, then the text (R1's); "merged" = one block holding both; "last" =
# the text, then the context block; "single" = the text alone, no context. Marker: "" = none beyond the automatic
# one; "addition" = an explicit 5-minute cache_control on the last block of the first addition; "context" = on the
# context block of the first user message.
CACHEPROBE_CHAIN_SPECS = (
    ("c1", "R1's request parameters", "r1", "two", ""),
    ("c2", "no thinking, effort, binding or binding beta", "plain", "two", ""),
    ("c3", "adaptive thinking and effort, no binding", "no-binding", "two", ""),
    ("p1", "marker on the last block of the first addition", "plain", "two", "addition"),
    ("p2", "context merged into one text block", "plain", "merged", ""),
    ("p3", "context block last", "plain", "last", ""),
    ("p4", "marker on the context block of the first user message", "plain", "two", "context"),
    # probe 1's request parameters (thinking disabled, effort low, 100 tokens) with probe 2's two-block message
    ("d", "probe 1's parameters, two-block user message", "off-low", "two", "", 100),
    # probe 2's plain parameters with probe 1's short single-block message (no context block at all)
    ("e", "plain parameters, short single-block user message", "plain", "single", ""),
    # one parameter of probe 1's request at a time, on R1's two-block user message
    ("f", "plain parameters, max_tokens 100 only", "plain", "two", "", 100),
    ("g", "thinking between_tools only", "between", "two", ""),
    ("h", "effort low only, no thinking", "effort-low", "two", ""),
)
# The chains a probe runs unless told otherwise
CACHEPROBE_DEFAULT_CHAINS = ("p1", "p2", "p3")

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

    def record_cache_probe(self, model: str) -> None:
        """The three requests of `check_openai_cache_key_order`."""
        for _ in OPENAI_CACHE_ORDERS:
            self._add(model, OPENAI_MAX_TOKENS, "-", "-", False)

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
        tool_plan: ToolPlan | None = None,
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


@contextmanager
def strict_thinking_binding(provider: BaseLLMProvider) -> Iterator[None]:
    """Send `prefix_mismatch_behavior: "error"` instead of Pincer's default `drop_block` while the block runs: under
    drop_block the API drops a thinking block that no longer fits its history and accepts the request, by design, so
    a check that needs the refusal asks for it. Only a real Anthropic-wire provider has the setting."""
    if not isinstance(provider, AnthropicCompatibleProvider):
        yield
        return
    original = provider._settings
    provider._settings = original.model_copy(update={"strict_thinking_binding": True})
    try:
        yield
    finally:
        provider._settings = original


async def check_edited_history(t: VoiceTarget) -> Outcome:
    """Q2c: a thinking block is valid only while everything before it is unchanged. The first request and the control
    are Pincer's own (drop_block); only the edited request asks the API to refuse a mismatch."""
    messages, _ = await _tool_step(t)
    messages[0] = LLMMessage(role=MessageRole.USER, content=messages[0].content + " Keep it short.")
    with strict_thinking_binding(t.provider):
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


# The cache check's three bodies: model first (how the 3.x SDK orders a request), the same again, then messages first
OPENAI_CACHE_ORDERS = (
    ("model", "messages", "max_completion_tokens", "prompt_cache_key"),
    ("model", "messages", "max_completion_tokens", "prompt_cache_key"),
    ("messages", "max_completion_tokens", "prompt_cache_key", "model"),
)


def _ordered_cache_body(model: str, order: tuple[str, ...]) -> dict[str, Any]:
    """One request, its keys in `order`: a ~1,400-token system prompt (past the 1,024 tokens OpenAI caches from)."""
    content = {
        "model": model,
        "messages": [
            {"role": "system", "content": f"You are a terse assistant. Reference table: {_CITY_FACTS}"},
            {"role": "user", "content": "Reply with the single word: pong"},
        ],
        "max_completion_tokens": OPENAI_MAX_TOKENS,
        "prompt_cache_key": OPENAI_CACHE_KEY,
    }
    return {key: content[key] for key in order}


async def _cached_tokens(provider: OpenAICompatibleProvider, body: dict[str, Any]) -> int:
    """The `cached_tokens` the endpoint reports for a request body sent exactly as given (key order kept)."""
    reply = await provider._client.post("/chat/completions", body=body, cast_to=object)
    usage = reply.get("usage") or {}
    return int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)


async def check_openai_cache_key_order(provider: BaseLLMProvider, model: str) -> Outcome:
    """Slice 4 left it open: the 3.x SDK puts `model` first in a chat completions body, the 2.x one did not. Does
    the prompt cache care? One long prompt is sent, sent again (the control: an identical repeat must hit the
    cache, or nothing can be said) and sent with its keys in another order; the reordered body must hit too."""
    if isinstance(provider, DryRunProvider):
        provider.record_cache_probe(model)
        return Outcome("PASS", "dry run")
    if not isinstance(provider, OpenAICompatibleProvider):
        raise AssertionError(f"not an OpenAI-wire provider: {type(provider).__name__}")
    first, repeat = OPENAI_CACHE_ORDERS[0], OPENAI_CACHE_ORDERS[1]
    cold = await _cached_tokens(provider, _ordered_cache_body(model, first))
    hit = await _cached_tokens(provider, _ordered_cache_body(model, repeat))
    if hit == 0:  # a cache needs a moment: once more after a pause
        await asyncio.sleep(OPENAI_CACHE_WAIT_S)
        hit = await _cached_tokens(provider, _ordered_cache_body(model, repeat))
    if hit == 0:
        return Outcome(
            "SKIP",
            f"the endpoint cached nothing on an identical repeat (cached {cold}, then 0 twice): the cache cannot be "
            "told apart from a miss, so the key order is not judged",
        )
    reordered = await _cached_tokens(provider, _ordered_cache_body(model, OPENAI_CACHE_ORDERS[2]))
    detail = f"cached {cold}, then {hit} on an identical repeat, then {reordered} reordered"
    if reordered == 0:
        return Outcome("FAIL", f"{detail}: the cache is not indifferent to key order")
    return Outcome("PASS", f"{detail}: the cache does not care about key order")


OPENAI_CHECKS: tuple[tuple[str, Callable[[BaseLLMProvider, str], Awaitable[Outcome]]], ...] = (
    ("openai-effort-low", check_openai_effort_low),
    ("openai-disabled", check_openai_disabled),
    ("openai-xhigh", check_openai_xhigh),
    ("openai-minimal", check_openai_minimal),
    ("openai-unrecognised", check_openai_unrecognised),
    ("openai-cache-key-order", check_openai_cache_key_order),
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


@dataclass(frozen=True)
class TurnScript:
    """A conversation a cost baseline can run: its turns, what each may call, and the limits that follow from it."""

    name: str
    turns: tuple[tuple[str, str | None], ...]
    topic_turn: int | None  # the 1-based turn that changes topic (D7 c); None for a one-topic conversation
    first_turn_tool: str | None  # a tool-name prefix turn 1's own list must offer; None: nothing is required
    max_tokens: int
    canned: dict[str, str]  # what a stubbed tool returns, by name prefix
    worst_case_gate: bool = False  # every paid request is admitted only if its own worst case fits under the cap


SCRIPTS = {
    "lviv": TurnScript("lviv", BASELINE_TURNS, TOPIC_CHANGE_TURN, None, BASELINE_MAX_TOKENS, BASELINE_CANNED_RESULTS),
    "weather": TurnScript(
        "weather",
        WEATHER_TURNS,
        None,
        "openweathermap__",
        WEATHER_MAX_TOKENS,
        {"openweathermap__": WEATHER_CANNED_RESULT},
        worst_case_gate=True,
    ),
}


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
        self.unpriced = 0  # requests whose model has no price: counted, not charged

    def admit(self) -> None:
        if self.sent >= self.limit:
            raise LiveLimitReached(f"request limit of {self.limit} reached; nothing more was sent")
        if self.spent >= self.max_cost_usd:
            raise LiveLimitReached(
                f"spend cap of ${self.max_cost_usd:.2f} reached (${self.spent:.4f}); nothing more was sent"
            )
        self.sent += 1

    def check(self, worst_case_usd: float) -> None:
        """Refuse a request whose own worst case would take the spend so far past the cap. Counts nothing: `admit`
        does, when the request is really sent."""
        if self.spent + worst_case_usd > self.max_cost_usd + 1e-9:
            raise LiveLimitReached(
                f"a request with a worst case ${worst_case_usd:.4f} would pass the spend cap of "
                f"${self.max_cost_usd:.2f} (${self.spent:.4f} spent); nothing more was sent"
            )

    def add_cost(self, usd: float) -> None:
        self.spent += usd


def worst_case_usd(
    prices: PriceTable,
    model: str,
    *,
    prompt_tokens: int,
    max_tokens: int,
    ttl: str = "1h",
    provider: str = "anthropic",
    cached_tokens: int = 0,
) -> float:
    """The most one request can cost: every prompt token written to the cache at the dearest rate its breakpoints can
    take (the 5-minute write, or the 1-hour one when the cache lifetime `ttl` is 1h) and every reply token the
    request allows. `cached_tokens` of the prompt are a prefix the request is known to read (the previous request of
    the conversation, seconds ago): they are priced at the read rate."""
    rates = prices.rates(model)
    if rates is None:
        raise UnpricedModelError(model)
    factor = prices.multipliers.get(provider, 1.0)
    dearest = max(rates.input, rates.cache_write, rates.cache_write_1h if ttl == "1h" else 0.0)
    return (
        factor
        * (cached_tokens * rates.cache_read + (prompt_tokens - cached_tokens) * dearest + max_tokens * rates.output)
        / 1e6
    )


@dataclass
class CapturedCall:
    """One request the provider sent: its kwargs as handed to the SDK, the client, and the SDK's final message."""

    kwargs: dict[str, Any]
    client: Any
    message: Any = None
    error: str = ""  # the API's refusal, verbatim, when it rejected the request
    finished: float = 0.0  # `_clock()` when the reply arrived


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
    thinking_blocks: int = 0  # thinking blocks in the reply
    tools_deferred: int = 0  # declared tools carrying `defer_loading`
    additions: int = 0  # tool_addition blocks the request carried
    betas: tuple[str, ...] = ()
    layout: dict[str, Any] = field(default_factory=dict)  # the request's shape: roles, block types, cache markers
    addition_names: tuple[tuple[str, ...], ...] = ()  # the tools each addition message names, in message order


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
    with_additions: int = 0  # request 1 as sent: both, and the addition messages after the user message

    @property
    def additions_tokens(self) -> int:
        """What the addition messages of request 1 added (0 in list mode, or when the count was not taken)."""
        return self.with_additions - self.full if self.with_additions else 0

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
class SelectionCheck:
    """The free preflight of a final run: whether the tool index is ready and the topic-change turn would be
    offered the tool it needs. `applies` is False when selection does not apply to the registry."""

    applies: bool
    ready: bool = False
    fresh: int = 0  # tools in turn 1's list
    surfaced: tuple[str, ...] = ()  # what the topic-change turn appends to it
    found: bool = False
    detail: str = ""
    later_added: tuple[tuple[str, ...], ...] = ()  # what each later turn would append, asked for with `later_prompts`

    @property
    def ok(self) -> bool:
        return not self.applies or (self.ready and self.found)


@dataclass
class Baseline:
    requests: list[RequestRecord] = field(default_factory=list)
    selection: SelectionCheck | None = None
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
        return (self.split.with_additions or self.split.full) - self.requests[0].usage.prompt_tokens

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
def capture_requests(
    gate: RequestGate,
    provider: str,
    prices: PriceTable,
    *,
    before_send: Callable[[AnthropicCompatibleProvider, dict[str, Any], CapturedCall | None], Awaitable[None]]
    | None = None,
) -> Iterator[list[CapturedCall]]:
    """Record every request an Anthropic provider sends while the block runs: its kwargs, its client and the
    SDK's final message, each admitted by `gate` first and priced when it returns. `_call_with_retry` is the
    one place the agent's requests pass through. `before_send(provider, kwargs, previous)` runs first (it raises
    `LiveLimitReached` to refuse a request); `previous` is the request sent before, None when there is none."""
    calls: list[CapturedCall] = []
    original = AnthropicCompatibleProvider._call_with_retry

    async def capturing(self: AnthropicCompatibleProvider, kwargs: dict[str, Any]) -> Any:
        if before_send is not None:
            await before_send(self, kwargs, calls[-1] if calls else None)
        gate.admit()
        call = CapturedCall(deepcopy(kwargs), self._client)
        calls.append(call)
        try:
            call.message = await original(self, kwargs)
            call.finished = _clock()
        except anthropic.APIStatusError as e:
            call.error = _api_error(e)
            raise
        gate.add_cost(_cost(call, provider, prices))
        return call.message

    AnthropicCompatibleProvider._call_with_retry = capturing  # type: ignore[method-assign]
    try:
        yield calls
    finally:
        AnthropicCompatibleProvider._call_with_retry = original  # type: ignore[method-assign]


@contextmanager
def meter_requests(gate: RequestGate, prices: PriceTable) -> Iterator[None]:
    """Count, price and cap every request an Anthropic provider builds while the block runs, whichever way it is sent
    (`complete`, `stream_turn` and `compact` all build their request with `_build_kwargs` and parse the reply with
    `_parse_response`, which `capture_requests` does not cover: a stream does not pass `_call_with_retry`). A model
    with no price is counted in `gate.unpriced`, not charged. Private methods again; the signature test pins them."""
    build, parse = AnthropicCompatibleProvider._build_kwargs, AnthropicCompatibleProvider._parse_response

    requested: dict[int, str] = {}  # the model each provider's latest request asked for: what it is priced as

    def metering_build(self: AnthropicCompatibleProvider, *args: Any, **kwargs: Any) -> dict[str, Any]:
        gate.admit()
        built = build(self, *args, **kwargs)
        requested[id(self)] = built["model"]
        return built

    def metering_parse(self: AnthropicCompatibleProvider, response: Any) -> Any:
        counts = _compaction_counts(response.usage) or _usage_counts(response.usage)
        try:
            gate.add_cost(
                prices.cost(self._provider_name, requested.get(id(self), response.model), TokenUsage(**counts))
            )
        except UnpricedModelError:
            gate.unpriced += 1
        return parse(self, response)

    AnthropicCompatibleProvider._build_kwargs = metering_build  # type: ignore[method-assign]
    AnthropicCompatibleProvider._parse_response = metering_parse  # type: ignore[method-assign]
    try:
        yield
    finally:
        AnthropicCompatibleProvider._build_kwargs = build  # type: ignore[method-assign]
        AnthropicCompatibleProvider._parse_response = parse  # type: ignore[method-assign]


_clock: Callable[[], float] = time.monotonic  # a test replaces it: the age of a cache entry is judged on this clock


def _sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _usage(call: CapturedCall) -> TokenUsage:
    """What a request was billed. A compaction call reports it in `usage.iterations` (its top-level counts are 0)."""
    return TokenUsage(**(_compaction_counts(call.message.usage) or _usage_counts(call.message.usage)))


def _cost(call: CapturedCall, provider: str, prices: PriceTable) -> float:
    return prices.cost(provider, call.kwargs["model"], _usage(call))


def _addition_blocks(messages: list[dict[str, Any]]) -> int:
    """The tool_addition blocks in a request's messages."""
    return sum(
        1
        for message in messages
        for block in (message["content"] if isinstance(message["content"], list) else [])
        if isinstance(block, dict) and block.get("type") == "tool_addition"
    )


def _block_sizes(content: Any) -> list[int]:
    """The length in characters of each text block of a message (a string is one block): their order, not their text."""
    if not isinstance(content, list):
        return [len(content)]
    return [len(b["text"]) for b in content if b.get("type") == "text"]


def _layout(kwargs: dict[str, Any]) -> dict[str, Any]:
    """The shape of a request, with no text: each message's role and its block types in order (a run of one type is
    `[type, count]`), the tools declared and deferred and which carry a cache marker, the system blocks and theirs,
    and the top-level automatic marker. What the API's cache saw, so two requests can be compared."""
    tools = kwargs.get("tools") or []

    def blocks(content: Any) -> list[list[Any]]:
        runs: list[list[Any]] = []
        for block in content if isinstance(content, list) else [{"type": "text"}]:
            kind = block.get("type", "?") + (":cache_control" if "cache_control" in block else "")
            if runs and runs[-1][0] == kind:
                runs[-1][1] += 1
            else:
                runs.append([kind, 1])
        return runs

    system = kwargs.get("system") or []
    return {
        "cache_control": kwargs.get("cache_control"),
        "tools": {
            "declared": len(tools),
            "deferred": sum(1 for t in tools if t.get("defer_loading")),
            "marked": [
                {
                    "index": i,
                    "name": t["name"],
                    "deferred": bool(t.get("defer_loading")),
                    "cache_control": t["cache_control"],
                }
                for i, t in enumerate(tools)
                if "cache_control" in t
            ],
        },
        "system": [{"blocks": 1, "cache_control": b.get("cache_control")} for b in system]
        if isinstance(system, list)
        else [{"blocks": 1, "cache_control": None}],
        "messages": [
            {"role": m["role"], "blocks": blocks(m["content"]), "chars": _block_sizes(m["content"])}
            for m in kwargs.get("messages") or []
        ],
        "params": {
            "max_tokens": kwargs.get("max_tokens"),
            "thinking": kwargs.get("thinking"),
            "effort": (kwargs.get("output_config") or {}).get("effort"),
            "betas": list(kwargs.get("betas") or []),
        },
    }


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
        thinking_blocks=sum(1 for b in message.content if b.type in ("thinking", "redacted_thinking")),
        tools_deferred=sum(1 for t in tools if t.get("defer_loading")),
        additions=_addition_blocks(call.kwargs.get("messages") or []),
        betas=tuple(call.kwargs.get("betas") or ()),
        layout=_layout(call.kwargs),
        addition_names=_addition_names(call.kwargs.get("messages") or []),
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
    """Count pieces of request 1 with the API's token counter (free, and the real tokenizer): the first user message
    alone, with the tools alone, with the system prompt alone, and with both. Tools and system are never counted
    together except in `full`, so each piece is a difference against the message alone. The pieces use the user
    message without the addition messages after it (an addition naming a tool the body does not declare is
    refused); one more count takes the request as sent, so what the additions added is a difference too. Deferred
    tools are counted under the beta that models them."""
    sent = first.kwargs["messages"]
    messages = [m for m in sent if m["role"] != "system"]
    tools, system = first.kwargs["tools"], first.kwargs["system"]
    marked = _nonce_suffix(nonce)
    clean = [{**t, "description": t["description"].removesuffix(marked)} for t in tools]
    wanted = set(always_included)
    betas = [TOOL_CHANGES_BETA] if any(t.get("defer_loading") for t in tools) else []

    async def count(*, history: list[dict[str, Any]] = messages, **declared: Any) -> int:
        gate.admit()
        body = {"model": first.kwargs["model"], "messages": history, **declared}
        if betas:
            counted = await first.client.beta.messages.count_tokens(betas=betas, **body)
        else:
            counted = await first.client.messages.count_tokens(**body)
        return int(counted.input_tokens)

    return TokenSplit(
        empty=await count(),
        tools_only=await count(tools=tools),
        tools_clean=await count(tools=clean),
        system_only=await count(system=system),
        full=await count(tools=tools, system=system),
        floor=await count(tools=[BASELINE_FLOOR_TOOL]),
        always_included=await count(tools=[t for t in clean if t["name"] in wanted]) if wanted else 0,
        with_additions=await count(history=sent, tools=tools, system=system),
    )


def mark_nonce(schemas: list[dict[str, Any]], nonce: str, core_names: Sequence[str]) -> list[dict[str, Any]]:
    """`schemas` with the run's marker where it makes the prefix new to the cache: on the first core tool, which is
    always declared in full (a deferred tool may not be part of the cache key), else on the first tool."""
    if core_names and any(t["name"] in set(core_names) for t in schemas):
        return nonce_first_core(schemas, nonce, core_names)
    return with_nonce(schemas, nonce)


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


async def warm_selection(
    core: BaselineCore,
    settings: Settings,
    first_prompt: str,
    topic_prompt: str | None,
    expected_prefix: str,
    *,
    first_expected: str = "",
    later_prompts: Sequence[str] = (),
    wait_s: float = FINAL_WARMUP_SECONDS,
    poll_s: float = 2.0,
) -> SelectionCheck:
    """Free (no API request): start the tool index's sync as `pincer run` does at startup and wait until a search
    answers, then ask the selector for turn 1's list and for what the topic-change turn appends to it. A tool
    index that is not built when a turn starts leaves the turn without the tool it needs (selection waits only
    `tool_selection_timeout`), which would void the measurement for a reason that has nothing to do with the
    feature; this finds out before anything is paid. `_ranked` is private, like `_head`: it is the one call that
    says whether the index answers."""
    selector = core.agent.tool_selector
    schemas = core.tools.get_schemas()
    if selector is None or not selector.applies(schemas):
        return SelectionCheck(applies=False, detail="selection does not apply to this registry")
    selector.start_sync(schemas)
    deadline = asyncio.get_running_loop().time() + wait_s
    while True:
        try:
            await selector._ranked(schemas, first_prompt, settings.tool_selection_max)
            break
        except Exception as e:  # not connected, still building, failed: every cause is "not ready yet"
            reason = f"{type(e).__name__}: {e}"
            if asyncio.get_running_loop().time() >= deadline:
                return SelectionCheck(applies=True, detail=f"the tool index was not ready after {wait_s:g}s ({reason})")
            await asyncio.sleep(min(poll_s, max(wait_s / 10, 0.01)))
    first = await selector.select(schemas, first_prompt)
    kept = [t["name"] for t in first]
    if first_expected and not any(name.startswith(first_expected) for name in kept):
        detail = f"turn 1's list holds {len(kept)} tools and no tool starting {first_expected!r} is in it"
        return SelectionCheck(True, True, len(kept), (), False, detail)
    if topic_prompt is None:  # a run that stops before the topic change only needs a ready index
        fresh = len(kept)
        detail = f"turn 1's list holds {fresh} tools"
        if first_expected:
            detail += f" ({', '.join(n for n in kept if n.startswith(first_expected))} among them)"
        later_added: list[tuple[str, ...]] = []
        for prompt in later_prompts:  # each turn appends to the list the turn before left
            grown = await selector.select(schemas, prompt, kept=kept)
            offered = [t["name"] for t in grown]
            later_added.append(tuple(name for name in offered if name not in kept))
            kept = offered
        if later_added:
            turns = (f"turn {n} appends {len(a)}: {', '.join(a) or '-'}" for n, a in enumerate(later_added, start=2))
            detail += f"; predicted from the user text alone: {'; '.join(turns)}"
        return SelectionCheck(True, True, fresh, (), True, detail, tuple(later_added))
    later = await selector.select(schemas, topic_prompt, kept=kept)
    offered = [t["name"] for t in later]
    added = [name for name in offered if name not in kept]
    found = any(name.startswith(expected_prefix) for name in offered)
    detail = (
        f"turn 1's list holds {len(kept)} tools; turn 3 appends {len(added)}: {', '.join(added) or '-'}; "
        f"{'a tool starting' if found else 'no tool starting'} {expected_prefix!r} is offered"
    )
    return SelectionCheck(True, True, len(kept), tuple(added), found, detail)


async def _canned_execute(
    name: str,
    arguments: dict[str, Any],
    context: dict[str, Any] | None = None,
    *,
    canned: dict[str, str] = BASELINE_CANNED_RESULTS,
) -> str:
    """Stands in for `ToolRegistry.execute`: the model's call gets a fixed answer and nothing runs."""
    for prefix, result in canned.items():
        if name.startswith(prefix):
            return result
    return BASELINE_DEFAULT_RESULT


def baseline_session_key(nonce: str) -> str:
    """The session a run's turns go to: its own, named by the run's nonce. The scratch database of an `--out-dir`
    outlives a run, so a fixed key would give the next run the last one's messages, tool picks and answers."""
    return f"{BASELINE_CHANNEL}:{BASELINE_USER}:{nonce}"


def _certain_read(previous: CapturedCall | None, ttl: str) -> int:
    """The prompt tokens a request is known to read from the cache: what the request before it read. That prefix was
    found in the cache seconds ago and a read renews it, so it is still there while less than the lifetime `ttl` has
    passed since that reply. What the previous request wrote is not counted (an addition at the end of a prompt was
    written again by the next request in the measured adaptive-thinking case), nor anything when the entry may have
    expired, nor anything of the first request, which reads nothing."""
    if previous is None or previous.message is None:
        return 0
    if _clock() - previous.finished >= CACHE_TTL_SECONDS[ttl]:
        return 0
    return int(_usage(previous).cache_read_tokens)


def _worst_case_check(
    gate: RequestGate, prices: PriceTable, ttl: str
) -> Callable[[AnthropicCompatibleProvider, dict[str, Any], CapturedCall | None], Awaitable[None]]:
    """The `before_send` of a run with a worst-case gate: count the request's prompt (free), then admit it only if the
    spend so far plus its worst case fits under the cap. Every prompt token is priced as a write at the dearest rate of
    the lifetime in use, except those the request is known to read (`_certain_read`), which are priced as reads."""

    async def check(
        provider: AnthropicCompatibleProvider, kwargs: dict[str, Any], previous: CapturedCall | None
    ) -> None:
        gate.admit()  # the count is a request of the plan
        tokens = await _count_prompt(provider, kwargs)
        gate.check(
            worst_case_usd(
                prices,
                kwargs["model"],
                prompt_tokens=tokens,
                cached_tokens=min(_certain_read(previous, ttl), tokens),
                max_tokens=kwargs["max_tokens"],
                ttl=ttl,
            )
        )

    return check


async def run_baseline(
    core: BaselineCore,
    settings: Settings,
    *,
    gate: RequestGate,
    nonce: str,
    prices: PriceTable,
    emit: Callable[[str], object] = print,
    warmup_s: float = FINAL_WARMUP_SECONDS,
    turns: int = len(BASELINE_TURNS),
    script: TurnScript = SCRIPTS["lviv"],
) -> Baseline:
    """The first `turns` of the script's five turns through the real agent loop; one record per request sent."""
    chosen = script.turns[:turns]
    baseline = Baseline(census=await registry_census(core.tools, core.mcp_manager, core.agent.tool_selector))
    names = core.tools.list_tools()
    for _prompt, expected in chosen:
        if expected is not None and not any(name.startswith(expected) for name in names):
            raise BaselineRefused(
                f"no registered tool starts with {expected!r}, so the topic-change turn cannot be answered"
            )
    real_execute, real_schemas = core.tools.execute, core.tools.get_schemas
    core.tools.execute = partial(_canned_execute, canned=script.canned)
    core.tools.get_schemas = lambda: mark_nonce(real_schemas(), nonce, baseline.census.always_included)
    try:
        baseline.selection = await warm_selection(
            core,
            settings,
            script.turns[0][0],
            script.turns[script.topic_turn - 1][0] if script.topic_turn and turns >= script.topic_turn else None,
            script.turns[script.topic_turn - 1][1] or "" if script.topic_turn else "",
            first_expected=script.first_turn_tool or "",
            wait_s=warmup_s,
        )
        if not baseline.selection.ok:
            raise BaselineRefused(f"tool selection preflight failed before any request: {baseline.selection.detail}")
        with capture_requests(
            gate,
            settings.default_provider,
            prices,
            before_send=_worst_case_check(gate, prices, settings.prompt_cache_ttl) if script.worst_case_gate else None,
        ) as calls:
            for number, (prompt, _expected) in enumerate(chosen, start=1):
                start = len(calls)
                try:
                    await core.agent.handle_message(
                        BASELINE_USER, BASELINE_CHANNEL, prompt, memory=False, session_key=baseline_session_key(nonce)
                    )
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


def baseline_plan(
    settings: Settings, turns: int = len(BASELINE_TURNS), script: TurnScript = SCRIPTS["lviv"]
) -> list[PlannedRequest]:
    """Every request a baseline sends, in order: the paid requests of its first `turns` turns (each behind the free
    count of its prompt when the script has a worst-case gate), then the free token counts."""
    target = f"{settings.default_provider}:{BASELINE_MODEL}"
    effort, thinking = settings.reasoning_effort or "-", settings.thinking or "-"

    def request(label: str, kind: str, max_tokens: int) -> PlannedRequest:
        return PlannedRequest(
            target, f"cost-baseline/{label}", BASELINE_MODEL, max_tokens, effort, thinking, False, kind
        )

    paid: list[PlannedRequest] = []

    def send(label: str) -> None:
        if script.worst_case_gate:
            paid.append(request(f"precount-{label}", "count_tokens", 0))
        paid.append(request(label, "messages", script.max_tokens))

    for number, (_prompt, expected) in enumerate(script.turns[:turns], start=1):
        send(f"turn-{number}")
        if expected is not None:  # the turn calls a tool, and its result goes back in one more request
            send(f"turn-{number}-tool-result")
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
    if "prompt_cache_ttl" in meta:
        lines.append(
            f"settings: cache ttl {meta['prompt_cache_ttl']}, tool cap {meta['tool_selection_max']} / headroom "
            f"{meta['tool_selection_headroom']}, tool changes on {meta['tool_changes_providers']}, "
            f"{meta['turns']} turn(s)"
        )
    if baseline.census is not None:
        lines += render_census(baseline.census)
    if baseline.selection is not None:
        lines.append(f"selection preflight: {baseline.selection.detail}")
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
    lines += render_tail_reads(baseline.requests)
    lines += [f"turn {turn} total: ${cost:.6f}" for turn, cost in baseline.turn_costs.items()]
    lines.append(
        f"total, {len(baseline.turn_costs)} turns / {len(baseline.requests)} requests: ${baseline.total_cost:.6f}"
    )
    if baseline.refused:
        lines.append(f"REFUSED: {baseline.refused}")
    return lines


def _redact_document(value: Any, settings: Settings) -> Any:
    """`value` with `redact` applied to every string in it, keys included, before it is dumped: `json.dumps` escapes
    a quote, a backslash or a non-ASCII character, so a key holding one would no longer match in the dumped text."""
    if isinstance(value, str):
        return redact(value, settings)
    if isinstance(value, dict):
        return {_redact_document(k, settings): _redact_document(v, settings) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_redact_document(v, settings) for v in value]
    return value


def write_json(path: Path, document: dict[str, Any], settings: Settings) -> None:
    """The one place a saved run is written: every string in it goes through `redact`, so that no configured key or
    base URL an API refusal echoed is in a file a developer may share as evidence."""
    path.write_text(json.dumps(_redact_document(document, settings), indent=2))


def save_baseline(
    baseline: Baseline, meta: dict[str, Any], out_dir: Path, settings: Settings, verdict: FinalVerdict | None = None
) -> Path:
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
                  "always_tokens": split.always_tokens, "additions_tokens": split.additions_tokens,
                  "reconciliation": baseline.reconciliation} if split else None,
        "selection": asdict(baseline.selection) if baseline.selection else None,
        "final_targets": {"verdict": verdict.verdict, "invalid": verdict.invalid,
                          "checks": [asdict(c) for c in verdict.checks]} if verdict else None,
        "requests": [asdict(r) for r in baseline.requests],
        "turn_costs": baseline.turn_costs,
        "total_cost": baseline.total_cost,
    }  # fmt: skip
    write_json(path, document, settings)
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


@contextmanager
def without_failover() -> Iterator[None]:
    """While the block runs `get_settings()` has no failover provider, whatever the environment or a .env configures.
    The router reads `get_settings()` itself (not the settings the harness holds), so the override is made where it
    reads: the environment, with the settings cache cleared on both sides so that the router's settings are built with
    it and everything read afterwards is built without it. The variable is put back as it was."""
    name = "PINCER_FALLBACK_PROVIDERS"
    before = os.environ.get(name)
    os.environ[name] = NO_FAILOVER
    get_settings.cache_clear()
    try:
        yield
    finally:
        if before is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = before
        get_settings.cache_clear()


async def build_real_core(settings: Settings, out_dir: Path, *, keep_compactor: bool = False) -> BaselineCore:
    """The app's own core, as `pincer run` builds it: the real registry (built-ins, every enabled MCP server,
    skills, the language tool, and send_file / send_image with no channel behind them), the real system-prompt
    builder and the real provider. Live glue: it starts the MCP servers (local subprocesses), so it is only
    exercised by a real run, never by the tests. `isolate_environment` has already pointed the database at a
    scratch file. Background compaction is switched off (a request nobody planned must not leave the machine)
    unless the run is the compaction pair, which plans it."""
    from pincer.cli.run import _build_core, _register_channel_bound_tools
    from pincer.db.engine import dispose_engines

    with without_failover():  # the router is built inside: a failover would send requests nobody counts or prices
        core = await _build_core(settings)
    _register_channel_bound_tools(core.tools, {})
    if not keep_compactor:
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


def _load_reference(ap: argparse.ArgumentParser, spec: str) -> dict[str, Any]:
    """The earlier baseline a run is judged against, read before anything else happens."""
    path = Path(spec)
    try:
        if not path.is_absolute():
            raise ValueError("an absolute path is required")
        reference = json.loads(path.read_text())
        reference["requests"][0]["usage"], reference["requests"][0]["cost_usd"], reference["total_cost"]  # noqa: B018
    except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
        ap.error(f"--compare: cannot use {spec!r} as a baseline ({type(e).__name__}: {e})")
    return dict(reference)


def _baseline_out_dir(ap: argparse.ArgumentParser, args: argparse.Namespace) -> Path | None:
    """The scratch directory of a live baseline, census or probe (a dry run needs none), or None."""
    if not (
        args.cost_baseline
        or args.census
        or args.selection_check
        or args.deferred_probe
        or args.compaction_pair
        or args.rejection_probe
        or args.cache_probe
    ):
        return None
    for flag, name in ((args.census, "--census"), (args.selection_check, "--selection-check")):
        if flag and args.dry_run:
            ap.error(f"{name} starts the MCP servers and sends no request: it has no dry run")
    if args.dry_run:
        return None
    if not args.out_dir or not Path(args.out_dir).is_absolute():
        ap.error("--out-dir DIR, an absolute path, is required for a live baseline, --census or --deferred-probe")
    return Path(args.out_dir)


def _baseline_main(
    args: argparse.Namespace,
    settings: Settings,
    build_core: Any,
    out_dir: Path | None,
    reference: dict[str, Any] | None = None,
) -> int:
    if problems := baseline_target_problems(settings):
        for problem in problems:
            print(f"  FAIL  baseline target: {problem}")
        return 1
    script = SCRIPTS[args.script or "lviv"]
    turns = args.turns or len(script.turns)
    max_cost = _max_cost(args)
    planned = baseline_plan(settings, turns, script)
    footer = (
        f"{len(planned)} requests ({sum(r.kind == 'count_tokens' for r in planned)} free token counts; "
        f"bound: {MAX_LIVE_REQUESTS} requests); "
        f"live stop at {len(planned) + BASELINE_SLACK_REQUESTS} requests or ${max_cost:.2f}"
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
    return asyncio.run(_baseline_live(args, settings, build_core, out_dir, reference))


def _max_cost(args: argparse.Namespace) -> float:
    """The spend cap of a live baseline: `--max-cost`, else the final measurement's cap when it is judged against a
    reference, else the slice 1 cap."""
    if args.max_cost is not None:
        return float(args.max_cost)
    if args.script == "weather":
        return WEATHER_MAX_COST_USD
    return FINAL_MAX_COST_USD if args.compare else BASELINE_MAX_COST_USD


async def _baseline_live(
    args: argparse.Namespace,
    settings: Settings,
    build_core: Any,
    out_dir: Path,
    reference: dict[str, Any] | None = None,
) -> int:
    core = await build_core(settings, out_dir)
    script = SCRIPTS[args.script or "lviv"]
    turns = args.turns or len(script.turns)
    try:
        if args.census:
            census = await registry_census(core.tools, core.mcp_manager, core.agent.tool_selector)
            for line in render_census(census):
                print(redact(line, settings))
            return 0
        if args.selection_check:
            topic = script.topic_turn
            check = await warm_selection(
                core,
                settings,
                script.turns[0][0],
                script.turns[topic - 1][0] if topic else None,
                script.turns[topic - 1][1] or "" if topic else "",
                first_expected=script.first_turn_tool or "",
                later_prompts=[prompt for prompt, _ in script.turns[1:]] if not topic else (),
            )
            print(redact(f"selection check: {check.detail}", settings))
            return 0 if check.ok else 1
        planned = baseline_plan(settings, turns, script)
        gate = RequestGate(len(planned) + BASELINE_SLACK_REQUESTS, _max_cost(args))
        nonce = secrets.token_hex(8)
        prices = load_price_table()
        try:
            baseline = await run_baseline(
                core,
                settings,
                gate=gate,
                nonce=nonce,
                prices=prices,
                emit=lambda line: print(redact(line, settings)),
                warmup_s=FINAL_WARMUP_SECONDS,
                turns=turns,
                script=script,
            )
        except BaselineRefused as e:
            print(redact(f"  FAIL  preflight: {e}", settings))
            return 1
    finally:
        await core.close()
    meta = {
        "model": BASELINE_MODEL,
        "effort": settings.reasoning_effort or "-",
        "thinking": settings.thinking or "-",
        "nonce": nonce,
        "session_key": baseline_session_key(nonce),
        "failover_disabled": list(getattr(args, "failover_disabled", ())),
        "script": script.name,
        "max_tokens": script.max_tokens,
        "source": source_state(Path(__file__).resolve().parents[1]),
        "prompt_cache_ttl": settings.prompt_cache_ttl,
        "tool_selection_max": settings.tool_selection_max,
        "tool_selection_headroom": settings.tool_selection_headroom,
        "tool_changes_providers": ",".join(settings.tool_changes_providers) or "none",
        "turns": turns,
        "max_cost_usd": gate.max_cost_usd,
    }
    for line in render_baseline(baseline, settings, meta):
        print(redact(line, settings))
    verdict = final_verdicts(baseline, reference, prices) if reference is not None else None
    if verdict is not None:
        for line in render_final(verdict):
            print(redact(line, settings))
    print(f"saved: {save_baseline(baseline, meta, out_dir, settings, verdict)}")
    if verdict is not None:
        return verdict.exit_code
    if script.worst_case_gate and (invalid := _one_topic_invalid(baseline)):
        print(redact(f"INVALID: {invalid}", settings))
        return 1
    return 0 if baseline.cold and not baseline.refused else 1


def _one_topic_invalid(baseline: Baseline) -> str:
    """Why a run of the one-topic script cannot be reported: any reason a final run is invalid (not cold, not deferred,
    cut short), or a reply that stopped on `max_tokens` (a truncated reply is not what the conversation costs)."""
    if invalid := _final_invalid(baseline):
        return invalid
    cut = [
        str(number) for number, r in enumerate(baseline.requests, start=1) if r.stop_reason == STOP_REASON_MAX_TOKENS
    ]
    return f"request {', '.join(cut)} stopped on max_tokens" if cut else ""


# ── Final measurement: the baseline script on the finished branch, judged against the baseline (slice 11) ──


@dataclass
class FinalVerdict:
    """The targets of D7 judged on a final run. `invalid` says why the run cannot be judged at all (it was not cold,
    not deferred, or cut short); a check whose `passed` is None could not be decided (UNPROVEN)."""

    invalid: str = ""
    checks: list[Check] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        if self.invalid:
            return "INVALID"
        decisive = [c for c in self.checks if c.decisive]
        if any(c.passed is False for c in decisive):
            return "MISSED"
        if any(c.passed is None for c in decisive):
            return "UNPROVEN"
        return "MET"

    @property
    def exit_code(self) -> int:
        """0: every target met. 3: a target missed (a result). 4: nothing missed, something unproven. 1: invalid."""
        return {"MET": 0, "MISSED": 3, "UNPROVEN": 4}.get(self.verdict, 1)


@dataclass(frozen=True)
class TailRead:
    """What one request did with the end of the request before it: the cached prefix of a request ends where its
    last block ends, and with adaptive thinking an addition there was not read back (R1, the cache probes)."""

    request: int  # 1-based, from 2
    turn: int
    previous_tail: str  # what the previous request's prompt ended with: "addition", "tool_result", "user", "unknown"
    new_tools: int  # the tools this request's own addition surfaces (0: it sends none)
    previous_prompt: int
    read: int
    unread: int  # the previous prompt this request did not read from the cache


def _tail_of(record: RequestRecord) -> str:
    """What a request's prompt ended with, from its saved layout: an addition, a tool result, or the user's text."""
    messages = record.layout.get("messages") or []
    if not messages:
        return "unknown"
    last = messages[-1]
    kinds = [kind.split(":")[0] for kind, _count in last["blocks"]]
    if last["role"] == "system" and "tool_addition" in kinds:
        return "addition"
    return "tool_result" if "tool_result" in kinds else "user"


def tail_reads(requests: Sequence[RequestRecord]) -> list[TailRead]:
    """One entry per request after the first: what the request before it ended with, how many tools this request's own
    addition surfaces, and how much of the previous prompt it did not read back from the cache."""
    reads = []
    for number, (previous, current) in enumerate(zip(requests, requests[1:], strict=False), start=2):
        fresh = current.addition_names[len(previous.addition_names) :]
        previous_prompt = previous.usage.prompt_tokens
        reads.append(
            TailRead(
                request=number,
                turn=current.turn,
                previous_tail=_tail_of(previous),
                new_tools=sum(len(group) for group in fresh),
                previous_prompt=previous_prompt,
                read=current.usage.cache_read_tokens,
                unread=max(0, previous_prompt - current.usage.cache_read_tokens),
            )
        )
    return reads


def render_tail_reads(requests: Sequence[RequestRecord]) -> list[str]:
    """What a deferred run prints about its tails: nothing when no request carried an addition."""
    if not any(r.additions for r in requests) or len(requests) < 2:
        return []
    lines = ["tail reads (what a request read of the end of the request before it):"]
    for read in tail_reads(requests):
        verdict = f"{read.unread:,} UNREAD" if read.unread > PROBE_READ_SLACK else "read back"
        lines.append(
            f"  request {read.request} (turn {read.turn}): the previous request ended with "
            f"{'an addition' if read.previous_tail == 'addition' else read.previous_tail.replace('_', ' ')}; "
            f"this one surfaces {read.new_tools} tools; read {read.read:,} of {read.previous_prompt:,} tokens of "
            f"the previous prompt: {verdict}"
        )
    return lines


def stable_prefix(previous: RequestRecord, current: RequestRecord) -> bool:
    """Whether `current` kept the cached prefix of `previous`: it read the whole previous prompt (to within the
    rounding of its uncached tail), and the declared tools and the system prompt are byte-identical. Writing its
    own new turn is allowed: what must not be written again is the system prompt, the tools and the cached
    history."""
    return (
        current.usage.cache_read_tokens >= previous.usage.prompt_tokens - PROBE_READ_SLACK
        and current.tools_sha256 == previous.tools_sha256
        and current.system_sha256 == previous.system_sha256
    )


def _input_side(usage: TokenUsage, prices: PriceTable, provider: str) -> float:
    """What a request's tokens cost without its output: the output of a thinking turn is not what the tools save."""
    return prices.cost(provider, BASELINE_MODEL, replace(usage, output_tokens=0))


def _final_invalid(final: Baseline) -> str:
    """Why a final run cannot be judged against the baseline, or ""."""
    if not final.requests:
        return "no request was sent"
    if final.refused:
        return f"the run stopped early: {final.refused}"
    if not final.cold:
        usage = final.requests[0].usage
        return f"request 1 was not a cold start (it read {usage.cache_read_tokens} tokens)"
    first = final.requests[0]
    if first.tools_deferred == 0 or TOOL_CHANGES_BETA not in first.betas:
        return "request 1 was not sent in deferred mode (no deferred tool, or no inline-tools beta): not the feature"
    return ""


def final_verdicts(
    final: Baseline, reference: dict[str, Any], prices: PriceTable, *, provider: str = "anthropic"
) -> FinalVerdict:
    """The final run against the baseline JSON `reference` (D7): request 1 at a quarter of the baseline's or less,
    the five turns at half or less, the right tool after the topic change, no thinking block dropped (and
    thinking present, or the zero reads as vacuous), and the prefix kept on every later request."""
    verdict = FinalVerdict(invalid=_final_invalid(final))
    if verdict.invalid:
        return verdict
    first = final.requests[0]
    ref_first = reference["requests"][0]
    ref_usage = TokenUsage(**ref_first["usage"])
    limit = FINAL_FIRST_REQUEST_SHARE * ref_first["cost_usd"]
    here, there = _input_side(first.usage, prices, provider), _input_side(ref_usage, prices, provider)
    verdict.checks.append(
        Check(
            "first request",
            first.cost_usd <= limit,
            f"request 1 cost ${first.cost_usd:.6f}, {first.cost_usd / ref_first['cost_usd']:.1%} of the baseline's "
            f"${ref_first['cost_usd']:.6f} (target {FINAL_FIRST_REQUEST_SHARE:.1%}, ${limit:.6f}); input side "
            f"${here:.6f} against ${there:.6f} ({here / there:.1%}); output {first.usage.output_tokens} tokens "
            f"against {ref_usage.output_tokens}",
        )
    )
    verdict.checks += [
        _total_check(final, reference),
        _topic_check(final),
        _thinking_check(final),
        _prefix_check(final),
    ]
    return verdict


def render_final(verdict: FinalVerdict, title: str = "final targets") -> list[str]:
    """What a judged run prints: the verdict, then one line per target (PASS, FAIL, UNPROVEN or SKIP)."""
    lines = [f"{title}: {verdict.verdict}" + (f" ({verdict.invalid})" if verdict.invalid else "")]
    for check in verdict.checks:
        status = {True: "PASS", False: "FAIL"}.get(check.passed, "UNPROVEN" if check.decisive else "SKIP")  # type: ignore[call-overload]
        lines.append(f"  {status}  {check.name}: {check.detail}")
    return lines


def _total_check(final: Baseline, reference: dict[str, Any]) -> Check:
    turns = max(r.turn for r in final.requests)
    if turns < len(BASELINE_TURNS):
        return Check(
            "five-turn total", None, f"not judged: the run covered {turns} of {len(BASELINE_TURNS)} turns", False
        )
    base = reference["total_cost"]
    limit = FINAL_TOTAL_SHARE * base
    return Check(
        "five-turn total",
        final.total_cost <= limit,
        f"{len(BASELINE_TURNS)} turns cost ${final.total_cost:.6f}, {final.total_cost / base:.1%} of the "
        f"baseline's ${base:.6f} (target {FINAL_TOTAL_SHARE:.1%}, ${limit:.6f})",
    )


def _topic_check(final: Baseline) -> Check:
    expected = BASELINE_TURNS[2][1] or ""
    turn = [r for r in final.requests if r.turn == 3]
    if not turn:
        return Check("topic change", None, "not judged: turn 3 was not run", False)
    called = [name for r in turn for name in r.tools_called]
    return Check(
        "topic change",
        any(name.startswith(expected) for name in called),
        f"turn 3 called: {', '.join(called) or 'no tool'} (a tool starting {expected!r} is expected)",
    )


def _thinking_check(final: Baseline) -> Check:
    dropped = sum(r.thinking_dropped for r in final.requests)
    thought = sum(r.thinking_blocks for r in final.requests)
    if dropped:
        return Check("thinking dropped", False, f"the API dropped {dropped} thinking blocks")
    if not thought:
        return Check(
            "thinking dropped",
            None,
            "0 dropped, but no reply carried a thinking block: there was nothing to drop, so this proves nothing",
        )
    return Check(
        "thinking dropped", True, f"0 dropped across {len(final.requests)} requests, {thought} thinking blocks"
    )


def _prefix_check(final: Baseline) -> Check:
    broken = [
        f"request {number}"
        for number, (before, now) in enumerate(zip(final.requests, final.requests[1:], strict=False), start=2)
        if not stable_prefix(before, now)
    ]
    if broken:
        return Check(
            "stable prefix", False, f"the cached prefix was not kept (read less than the previous prompt, or the tools "
            f"or system prompt changed): {', '.join(broken)}"
        )  # fmt: skip
    return Check("stable prefix", True, f"each of requests 2 to {len(final.requests)} read the whole previous prompt")


# ── Compaction pair: does the API accept our re-surfacing addition beside the block's own `tool_changes` ──


@dataclass
class PairStep:
    """One request of the pair. `record` is None for a request the API rejected (`error` says how)."""

    label: str
    record: RequestRecord | None
    error: str = ""


@dataclass
class CompactionPair:
    steps: list[PairStep] = field(default_factory=list)
    selection: SelectionCheck | None = None
    invalid: str = ""  # why nothing can be concluded (settings, no block returned); "" when the pair ran
    refused: str = ""  # a spend or request ceiling was reached
    block_keys: tuple[str, ...] = ()  # the fields of the compaction block the API returned
    summary_chars: int = 0
    tool_changes: Any = None  # the block's `tool_changes` as returned; None when the block carries none
    block_first: bool | None = None  # the request after the compaction starts with the block
    surfaced_before: tuple[str, ...] = ()  # what the conversation had surfaced when it was compacted
    additions_after: tuple[tuple[str, ...], ...] = ()  # each addition message of the request after the block
    accepted: bool | None = None  # the API accepted that request
    rejection: str = ""  # its refusal, verbatim
    retried: bool = False  # that request was sent again (an endpoint switched a feature off)
    agent_error: str = ""


def pair_settings_problems(settings: Settings) -> list[str]:
    """Why the configured settings cannot show the pair: the reasoning turn has to think (effort high) and the
    compaction has to fall due after a turn of a few thousand tokens."""
    problems = []
    if settings.reasoning_effort != PAIR_EFFORT:
        problems.append(
            f"reasoning_effort is {settings.reasoning_effort!r}; the pair needs {PAIR_EFFORT!r} so turn 1 thinks "
            f"(PINCER_REASONING_EFFORT={PAIR_EFFORT})"
        )
    if settings.compact_at_tokens > PAIR_COMPACT_AT_MAX:
        problems.append(
            f"compact_at_tokens is {settings.compact_at_tokens}; the pair needs at most {PAIR_COMPACT_AT_MAX} so a "
            "compaction falls due (PINCER_COMPACT_AT_TOKENS=2000 PINCER_COMPACT_TO_TOKENS=1000)"
        )
    return problems


def _names_in(value: Any) -> set[str]:
    """Every tool name in a JSON value (the `name` of each dict, at any depth): the shape of `tool_changes` is the
    API's, so the names are read from wherever it puts them."""
    if isinstance(value, dict):
        found = {value["name"]} if isinstance(value.get("name"), str) else set()
        return found.union(*(_names_in(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_names_in(v) for v in value))
    return set()


def _addition_names(messages: list[dict[str, Any]]) -> tuple[tuple[str, ...], ...]:
    """The tools each addition message of a request names, in message order."""
    return tuple(
        tuple(b["tool"]["name"] for b in m["content"] if b.get("type") == "tool_addition")
        for m in messages
        if m["role"] == "system" and isinstance(m["content"], list)
    )


def _starts_with_block(messages: list[dict[str, Any]]) -> bool:
    """The request's first message is, or starts with, the compaction block."""
    content = messages[0]["content"] if messages else None
    return isinstance(content, list) and bool(content) and content[0].get("type") == "compaction"


def pair_plan(settings: Settings) -> list[PlannedRequest]:
    """Every request the pair sends, in order."""
    target = f"{settings.default_provider}:{BASELINE_MODEL}"
    effort, thinking = PAIR_EFFORT, settings.thinking or "-"
    return [
        PlannedRequest(
            target, f"compaction-pair/{label}", BASELINE_MODEL, PAIR_MAX_TOKENS, effort, thinking, False, "messages"
        )
        for label in PAIR_LABELS
    ]


async def run_compaction_pair(
    core: BaselineCore,
    settings: Settings,
    *,
    gate: RequestGate,
    nonce: str,
    prices: PriceTable,
    emit: Callable[[str], object] = print,
    warmup_s: float = FINAL_WARMUP_SECONDS,
) -> CompactionPair:
    """Turn 1 (a reasoning question), turn 2 (the topic change: a tool call and its answer), a server compaction
    after turn 2, then turn 3: the request that carries the block and our re-surfacing addition. Through the real
    agent and its own compactor; what is observed is whether the block carries `tool_changes`, what the request
    after it sent, and whether the API accepted it. Turn 1 runs without a compactor, so the compaction falls due
    once, after turn 2; it is switched off again before turn 3."""
    pair = CompactionPair()
    if problems := pair_settings_problems(settings):
        pair.invalid = "; ".join(problems)
        return pair
    compactor = core.agent._compactor
    if compactor is None:
        pair.invalid = "the agent has no compactor (build the core with the compactor kept)"
        return pair
    census = await registry_census(core.tools, core.mcp_manager, core.agent.tool_selector)
    real_execute, real_schemas = core.tools.execute, core.tools.get_schemas
    core.tools.execute = _canned_execute
    core.tools.get_schemas = lambda: mark_nonce(real_schemas(), nonce, census.always_included)
    expected = BASELINE_TURNS[TOPIC_CHANGE_TURN - 1][1] or ""
    try:
        pair.selection = await warm_selection(core, settings, PAIR_TURNS[0], PAIR_TURNS[1], expected, wait_s=warmup_s)
        if not pair.selection.ok:
            raise BaselineRefused(f"tool selection preflight failed before any request: {pair.selection.detail}")
        with capture_requests(gate, settings.default_provider, prices) as calls:
            await _pair_turns(
                core, compactor, pair, calls, prices, settings.default_provider, baseline_session_key(nonce)
            )
    except LiveLimitReached as e:
        pair.refused = str(e)
    finally:
        core.tools.execute, core.tools.get_schemas = real_execute, real_schemas
        core.agent._compactor = compactor
    return pair


async def _pair_turns(
    core: BaselineCore,
    compactor: Any,
    pair: CompactionPair,
    calls: list[CapturedCall],
    prices: PriceTable,
    provider: str,
    session_key: str,
) -> None:
    agent = core.agent

    async def turn(prompt: str) -> str:
        try:
            await agent.handle_message(BASELINE_USER, BASELINE_CHANNEL, prompt, memory=False, session_key=session_key)
        except LiveLimitReached:
            raise
        except Exception as e:  # a rejected request surfaces here; the capture has its wording
            return f"{type(e).__name__}: {e}"
        return ""

    agent._compactor = None  # turn 1 must not fall due: the compaction is for the conversation after turn 2
    pair.agent_error = await turn(PAIR_TURNS[0])
    agent._compactor = compactor
    first_end = len(calls)
    pair.agent_error = pair.agent_error or await turn(PAIR_TURNS[1])
    await agent.wait_compactions()
    agent._compactor = None  # the block is adopted by the next request; no second compaction may start
    before = [c for c in calls if c.message is not None and "compaction" not in c.kwargs.get("extra_body", {})]
    asking = next((c for c in calls[first_end:] if "compaction" in c.kwargs.get("extra_body", {})), None)
    labels = iter(PAIR_LABELS[:3])
    for call in calls[: calls.index(asking)] if asking is not None else calls:
        label = next(labels, "turn-2-tool-result")
        pair.steps.append(PairStep(label, _record(1 if label == "turn-1" else 2, call, provider, prices)))
    if asking is None or asking.message is None:
        pair.invalid = "no compaction request was made after turn 2 (the compaction was not due, or was refused)"
        return
    pair.steps.append(PairStep("compaction", _record(2, asking, provider, prices)))
    block = next((b for b in asking.message.content if b.type == "compaction"), None)
    if block is None:
        pair.invalid = f"the compaction returned no compaction block (stop_reason {asking.message.stop_reason})"
        return
    dumped = block.model_dump(mode="json", exclude_none=True)
    pair.block_keys = tuple(sorted(dumped))
    pair.summary_chars = len(dumped.get("content") or "")
    pair.tool_changes = dumped.get("tool_changes")
    pair.surfaced_before = tuple(sorted({n for names in _addition_names(before[-1].kwargs["messages"]) for n in names}))
    start = calls.index(asking) + 1
    pair.agent_error = pair.agent_error or await turn(PAIR_TURNS[2])
    after = calls[start:]
    if not after:
        pair.invalid = f"no request followed the compaction ({pair.agent_error or 'nothing was sent'})"
        return
    sent = after[0]
    pair.block_first = _starts_with_block(sent.kwargs["messages"])
    pair.additions_after = _addition_names(sent.kwargs["messages"])
    pair.retried = len(after) > 1
    pair.accepted = sent.message is not None
    pair.rejection = sent.error
    for call in after:
        pair.steps.append(PairStep("turn-3", _record(3, call, provider, prices) if call.message else None, call.error))


def pair_notes(pair: CompactionPair) -> list[str]:
    """What the pair observed, apart from its verdict: the block's fields and whether it carries `tool_changes`."""
    notes = [f"the block's fields: {', '.join(pair.block_keys) or '-'}; its summary is {pair.summary_chars} chars"]
    ours = {n for names in pair.additions_after for n in names}
    if pair.tool_changes is None:
        notes.append("the block carries no tool_changes, so our addition repeats nothing it names")
    else:
        theirs = _names_in(pair.tool_changes)
        notes.append(
            f"the block carries tool_changes naming {len(theirs)} tools; our addition names {len(ours)} tools, "
            f"{len(ours & theirs)} of them also in tool_changes"
        )
    if pair.retried:
        notes.append("the request after the block was sent again (the endpoint switched a feature off)")
    return notes


def pair_verdict(pair: CompactionPair) -> FinalVerdict:
    """The pair judged: the block came first, one addition named what the conversation had surfaced, the API
    accepted the request, and no thinking block was dropped."""
    verdict = FinalVerdict(invalid=pair.invalid or pair.refused)
    if verdict.invalid:
        return verdict
    ours = set().union(*map(set, pair.additions_after))
    verdict.checks += [
        Check("block first", pair.block_first is True, f"the request after the compaction starts with the block: "
              f"{pair.block_first}"),
        Check(
            "one addition",
            len(pair.additions_after) == 1 and set(pair.surfaced_before) <= ours,
            f"{len(pair.additions_after)} addition message(s) after the compaction naming {len(ours)} tools; "
            f"{len(ours & set(pair.surfaced_before))} of the {len(pair.surfaced_before)} surfaced before it are in it "
            "(tools the new turn picked may be in it too)",
        ),
        Check(
            "next request accepted",
            pair.accepted,
            "the API accepted it" if pair.accepted else f"the API refused it: {pair.rejection or pair.agent_error}",
        ),
        _thinking_check(Baseline(requests=[s.record for s in pair.steps if s.record is not None])),
    ]  # fmt: skip
    return verdict


def render_pair(pair: CompactionPair, settings: Settings, meta: dict[str, Any]) -> list[str]:
    """What the pair prints: its settings, the preflight, every request, what it observed and the verdict."""
    lines = [
        f"compaction pair: {meta['model']} effort={settings.reasoning_effort} thinking={settings.thinking or '-'} "
        f"nonce={meta['nonce']} compact_at={settings.compact_at_tokens} max_tokens={meta['max_tokens']}",
        f"source: HEAD {meta['source']['head']}, base {meta['source']['base']}",
    ]
    if pair.selection is not None:
        lines.append(f"selection preflight: {pair.selection.detail}")
    for step in pair.steps:
        if step.record is None:
            lines.append(f"step {step.label}: REJECTED {step.error}")
            continue
        r, u = step.record, step.record.usage
        lines.append(
            f"step {step.label}: input={u.input_tokens} write5m={u.cache_write_5m_tokens} "
            f"write1h={u.cache_write_1h_tokens} read={u.cache_read_tokens} out={u.output_tokens} "
            f"cost=${r.cost_usd:.6f} stop={r.stop_reason} dropped={r.thinking_dropped} "
            f"thinking={r.thinking_blocks} deferred={r.tools_deferred} additions={r.additions}"
        )
    if pair.block_keys:
        lines += pair_notes(pair)
    lines.append(f"total: ${sum(s.record.cost_usd for s in pair.steps if s.record):.6f}")
    if pair.refused:
        lines.append(f"REFUSED: {pair.refused}")
    return [*lines, *render_final(pair_verdict(pair), "compaction pair")]


def save_pair(pair: CompactionPair, meta: dict[str, Any], out_dir: Path, settings: Settings) -> Path:
    """The pair as JSON under `out_dir`. The summary's text is not saved, only its length."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"pair-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    document = {
        "meta": meta,
        "verdict": pair_verdict(pair).verdict,
        "invalid": pair.invalid,
        "refused": pair.refused,
        "block_keys": pair.block_keys,
        "summary_chars": pair.summary_chars,
        "tool_changes": pair.tool_changes,
        "block_first": pair.block_first,
        "surfaced_before": pair.surfaced_before,
        "additions_after": pair.additions_after,
        "accepted": pair.accepted,
        "rejection": pair.rejection,
        "retried": pair.retried,
        "agent_error": pair.agent_error,
        "selection": asdict(pair.selection) if pair.selection else None,
        "steps": [
            {"label": s.label, "error": s.error, "record": asdict(s.record) if s.record else None} for s in pair.steps
        ],
        "total_cost": sum(s.record.cost_usd for s in pair.steps if s.record),
    }
    write_json(path, document, settings)
    return path


def _pair_main(args: argparse.Namespace, settings: Settings, build_core: Any, out_dir: Path | None) -> int:
    problems = [*baseline_target_problems(settings), *pair_settings_problems(settings)]
    if problems and not args.dry_run:
        for problem in problems:
            print(f"  FAIL  pair settings: {problem}")
        return 1
    planned = pair_plan(settings)
    footer = (
        f"{len(planned)} requests (bound: {MAX_LIVE_REQUESTS} requests); live stop at "
        f"{len(planned) + BASELINE_SLACK_REQUESTS} requests or ${PAIR_MAX_COST_USD:.2f}"
    )
    if args.dry_run:
        for request in planned:
            print(redact(_plan_line(request), settings))
        print(f"\n{footer}; nothing was sent")
        return 0
    assert out_dir is not None  # `_baseline_out_dir` requires it for a live run
    if (problem := scratch_database_problem(settings, out_dir)) is not None:
        print(f"  FAIL  database: {problem}")
        return 1
    return asyncio.run(_pair_live(settings, build_core, out_dir, len(planned), args.failover_disabled))


async def _pair_live(
    settings: Settings, build_core: Any, out_dir: Path, planned: int, failover_disabled: Sequence[str] = ()
) -> int:
    core = await build_core(settings, out_dir, keep_compactor=True)
    nonce = secrets.token_hex(8)
    try:
        gate = RequestGate(planned + BASELINE_SLACK_REQUESTS, PAIR_MAX_COST_USD)
        try:
            pair = await run_compaction_pair(
                core,
                settings,
                gate=gate,
                nonce=nonce,
                prices=load_price_table(),
                emit=lambda line: print(redact(line, settings)),
                warmup_s=FINAL_WARMUP_SECONDS,
            )
        except BaselineRefused as e:
            print(redact(f"  FAIL  preflight: {e}", settings))
            return 1
    finally:
        await core.close()
    meta = {
        "model": BASELINE_MODEL,
        "nonce": nonce,
        "session_key": baseline_session_key(nonce),
        "failover_disabled": list(failover_disabled),
        "max_tokens": PAIR_MAX_TOKENS,
        "source": source_state(Path(__file__).resolve().parents[1]),
        "max_cost_usd": PAIR_MAX_COST_USD,
        "compact_at_tokens": settings.compact_at_tokens,
        "compact_to_tokens": settings.compact_to_tokens,
        "prompt_cache_ttl": settings.prompt_cache_ttl,
    }
    for line in render_pair(pair, settings, meta):
        print(redact(line, settings))
    print(f"saved: {save_pair(pair, meta, out_dir, settings)}")
    return pair_verdict(pair).exit_code


# ── Rejection probe: what Anthropic itself says when a request about tool changes is refused ──


@dataclass
class RejectionResult:
    label: str
    status: int  # 200 when the API took the request
    message: str  # its refusal as it said it (status included), or "accepted"
    learned: tuple[str, ...] = ()  # the features Pincer's matcher would switch off for the endpoint on this refusal
    cost_usd: float = 0.0


@dataclass
class RejectionProbe:
    results: list[RejectionResult] = field(default_factory=list)
    invalid: str = ""  # the control was refused: nothing the probe says can be trusted
    refused: str = ""  # a request or spend ceiling was reached
    unknown_beta_format: bool | None = None  # Pincer's unknown-beta matcher reads the text the API gave

    @property
    def verdict(self) -> str:
        if self.invalid:
            return "INVALID"
        if self.refused:
            return "INCOMPLETE"
        return "DONE"

    @property
    def exit_code(self) -> int:
        return 0 if self.verdict == "DONE" else 1


def _rejection_bodies(model: str) -> dict[str, tuple[dict[str, Any], tuple[str, ...]]]:
    """The six one-token requests (body, betas) of the probe: one the API must take, then the five ways of getting it
    wrong that an endpoint without the feature, or a request of ours with a bug in it, would hit."""
    tools = [
        {"name": "probe_core", "description": "A tool.", "input_schema": {"type": "object", "properties": {}}},
        {
            "name": "probe_deferred",
            "description": "A deferred tool.",
            "input_schema": {"type": "object", "properties": {}},
            "defer_loading": True,
        },
    ]
    user = {"role": "user", "content": "Say hi."}

    def asking(*, names: tuple[str, ...] = ("probe_deferred",), model_: str = model) -> dict[str, Any]:
        return {"model": model_, "max_tokens": 1, "tools": tools, "messages": [user, tool_addition(names)]}

    return {
        "control": (asking(), (TOOL_CHANGES_BETA,)),
        "defer-no-beta": ({"model": model, "max_tokens": 1, "tools": tools, "messages": [user]}, ()),
        "addition-no-beta": (asking(), ()),
        "unknown-beta": (asking(), (REJECT_UNKNOWN_BETA,)),
        "other-model": (asking(model_=REJECT_OTHER_MODEL), (TOOL_CHANGES_BETA,)),
        "undeclared": (asking(names=(REJECT_UNDECLARED_TOOL,)), (TOOL_CHANGES_BETA,)),
    }


def rejection_plan(settings: Settings) -> list[PlannedRequest]:
    target = f"{settings.default_provider}:{BASELINE_MODEL}"
    return [
        PlannedRequest(target, f"rejection-probe/{label}", BASELINE_MODEL, 1, "-", "-", False, "messages")
        for label in REJECT_LABELS
    ]


async def run_rejection_probe(
    provider: AnthropicCompatibleProvider,
    settings: Settings,
    *,
    gate: RequestGate,
    prices: PriceTable,
    emit: Callable[[str], object] = print,
) -> RejectionProbe:
    """Send the six requests in order (the control first: if the API refuses it the probe stops) and record the
    refusals verbatim. A refused request is not billed; one the API takes instead is priced. The bodies are tiny
    (two small tools, one token out), so an unexpected 200 costs about a thousand input tokens."""
    probe = RejectionProbe()
    for label, (body, betas) in _rejection_bodies(BASELINE_MODEL).items():
        try:
            gate.admit()
        except LiveLimitReached as e:
            probe.refused = str(e)
            return probe
        try:
            # streamed, like every request of the provider: the final message is the reply
            api, extra = (
                (provider._client.beta.messages, {"betas": list(betas)}) if betas else (provider._client.messages, {})
            )
            async with api.stream(**body, **extra) as stream:
                reply = await stream.get_final_message()
        except anthropic.APIStatusError as e:
            result = RejectionResult(
                label, e.status_code, _api_error(e), tuple(sorted(f.value for f in unsupported_features(e)))
            )
            if label == "unknown-beta":
                probe.unknown_beta_format = _UNKNOWN_BETA.search(anthropic_error_field(e, "message")) is not None
        else:
            cost = prices.cost("anthropic", body["model"], TokenUsage(**_usage_counts(reply.usage)))
            gate.add_cost(cost)
            result = RejectionResult(label, 200, "accepted", (), cost)
        probe.results.append(result)
        emit(f"probe {label}: {result.message} -> Pincer switches off: {', '.join(result.learned) or 'nothing'}")
        if label == "control" and result.status != 200:
            probe.invalid = f"the control was refused ({result.message}): the rest says nothing about the feature"
            return probe
    return probe


def save_rejection_probe(probe: RejectionProbe, meta: dict[str, Any], out_dir: Path, settings: Settings) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"rejections-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    document = {
        "meta": meta,
        "verdict": probe.verdict,
        "invalid": probe.invalid,
        "refused": probe.refused,
        "unknown_beta_format": probe.unknown_beta_format,
        "results": [asdict(r) for r in probe.results],
    }
    write_json(path, document, settings)
    return path


def _rejection_main(args: argparse.Namespace, settings: Settings, build: BuildFn, out_dir: Path | None) -> int:
    if problems := baseline_target_problems(settings):
        for problem in problems:
            print(f"  FAIL  rejection probe target: {problem}")
        return 1
    planned = rejection_plan(settings)
    footer = (
        f"{len(planned)} requests (bound: {MAX_LIVE_REQUESTS} requests); live stop at "
        f"{len(planned) + BASELINE_SLACK_REQUESTS} requests or ${REJECT_MAX_COST_USD:.2f}"
    )
    if args.dry_run:
        for request in planned:
            print(redact(_plan_line(request), settings))
        print(f"\n{footer}; nothing was sent")
        return 0
    assert out_dir is not None  # `_baseline_out_dir` requires it for a live run
    return asyncio.run(_rejection_live(settings, build, out_dir, len(planned)))


async def _rejection_live(settings: Settings, build: BuildFn, out_dir: Path, planned: int) -> int:
    provider = build(settings, "anthropic", BASELINE_MODEL)
    try:
        probe = await run_rejection_probe(
            cast("AnthropicCompatibleProvider", provider),
            settings,
            gate=RequestGate(planned + BASELINE_SLACK_REQUESTS, REJECT_MAX_COST_USD),
            prices=load_price_table(),
            emit=lambda line: print(redact(line, settings)),
        )
    finally:
        await provider.close()
    meta = {
        "model": BASELINE_MODEL,
        "other_model": REJECT_OTHER_MODEL,
        "source": source_state(Path(__file__).resolve().parents[1]),
    }
    why = f" ({probe.invalid or probe.refused})" if probe.invalid or probe.refused else ""
    print(redact(f"rejection probe: {probe.verdict}{why}", settings))
    print(f"unknown-beta text read by Pincer's matcher: {probe.unknown_beta_format}")
    print(f"saved: {save_rejection_probe(probe, meta, out_dir, settings)}")
    return probe.exit_code


# ── Cache-read probe: is a tool addition read back from the cache when an assistant reply follows it? ──


@dataclass
class CacheChain:
    """One chain: request A (writes the conversation's first turn and its addition) and request B (the reply, a
    second user turn, and what the chain tests), each a `RequestRecord`."""

    name: str
    label: str
    a: RequestRecord
    b: RequestRecord | None = None
    error: str = ""  # the API's refusal of B, verbatim, when it refused it

    @property
    def unread(self) -> int:
        """What of A's prompt B did not read back."""
        return self.a.usage.prompt_tokens - (self.b.usage.cache_read_tokens if self.b else 0)

    @property
    def read_through_addition(self) -> bool:
        """B read the whole of A's prompt, A's addition included (to within the rounding of its tail)."""
        return self.b is not None and self.unread <= PROBE_READ_SLACK


@dataclass
class CacheProbe:
    chains: list[CacheChain] = field(default_factory=list)
    invalid: str = ""
    refused: str = ""

    @property
    def verdict(self) -> str:
        if self.invalid:
            return "INVALID"
        if self.refused:
            return "INCOMPLETE"
        return "DONE"

    @property
    def exit_code(self) -> int:
        return 0 if self.verdict == "DONE" else 1


def _cacheprobe_registry(prefix: str = "full") -> list[dict[str, Any]]:
    """Twenty core tools, thirty deferred ones, and a core tool last (the tools breakpoint then sits on the last tool,
    as in production). Each description is long enough for a definition to cost a hundred tokens or more, so the
    prefix (core tools and system prompt) is about 9,700 tokens, as the real one is 9,200."""
    filler = "Looks up one kind of record by its identifier and returns its fields as a short structured object. "

    def tool(name: str, repeats: int) -> dict[str, Any]:
        return {
            "name": name,
            "description": f"{name}: {filler * repeats}",
            "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        }

    small = prefix == "small"
    count = CACHEPROBE_SMALL_CORE_COUNT if small else CACHEPROBE_CORE_COUNT
    core = [tool(f"probe_core_{i:02d}", CACHEPROBE_SMALL_CORE_REPEATS if small else 7) for i in range(count)]
    deferred = [tool(f"probe_tool_{i:02d}", 2 if small else 5) for i in range(CACHEPROBE_TOOL_COUNT)]
    return [*core[:-1], *deferred, core[-1]]


def _cacheprobe_names() -> tuple[frozenset[str], list[str], list[str]]:
    """The core names, the tools the first turn surfaces, and the tools the second turn adds."""
    registry = _cacheprobe_registry()
    core = frozenset(t["name"] for t in registry if t["name"].startswith("probe_core_"))
    deferred = [t["name"] for t in registry if t["name"] not in core]
    first = deferred[:CACHEPROBE_FIRST_TOOLS]
    return core, first, deferred[CACHEPROBE_FIRST_TOOLS : CACHEPROBE_FIRST_TOOLS + CACHEPROBE_NEXT_TOOLS]


def _breakpoints(kwargs: dict[str, Any]) -> int:
    """The cache breakpoints of a request: the top-level automatic one and every block that carries a marker."""
    count = 1 if kwargs.get("cache_control") else 0
    count += sum(1 for tool in kwargs.get("tools") or [] if "cache_control" in tool)
    system = kwargs.get("system")
    count += sum(1 for block in system if "cache_control" in block) if isinstance(system, list) else 0
    for message in kwargs.get("messages") or []:
        content = message["content"]
        count += sum(1 for block in content if "cache_control" in block) if isinstance(content, list) else 0
    return count


def _chain_requests(
    provider: AnthropicCompatibleProvider,
    registry: list[dict[str, Any]],
    *,
    chain_nonce: str,
    chain: ProbeChain,
    reply: LLMResponse | None,
    prefix: str = "full",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The two requests of a chain as Pincer builds them (`_build_kwargs` with a ToolPlan): A is [user, addition of the
    first tools]; B is A's messages, the reply (a stand-in text when `reply` is None, for a dry run), a second user
    turn and an addition of new tools after it. The chain says how the user messages are laid out (`blocks`), what
    the request parameters are (`variant`) and where an explicit 5-minute cache_control goes (`marker`; B carries it,
    on the last block of A's addition or on the first user message's context block). A request over the API's
    breakpoint limit is refused here, before anything is sent."""
    core, first_names, next_names = _cacheprobe_names()
    plan = ToolPlan(registry, core)
    facts = (
        _CITY_FACTS[:CACHEPROBE_SMALL_SYSTEM_CHARS]
        if prefix == "small"
        else " ".join([_CITY_FACTS] * CACHEPROBE_SYSTEM_REPEATS)
    )
    system = CACHEPROBE_SYSTEM.format(facts=facts)
    surfaced = {*first_names, *next_names}
    kept = [t for t in registry if t["name"] in core or t["name"] in surfaced]
    merged = chain.blocks == "merged"  # the context goes into the text itself: one block, not two
    context = "" if merged or chain.blocks == "single" else CACHEPROBE_CONTEXT  # "single": no context at all

    def said(text_: str) -> str:
        return f"{CACHEPROBE_CONTEXT}\n\n{text_}" if merged else text_

    user1 = LLMMessage(
        role=MessageRole.USER,
        content=said(f"{CACHEPROBE_TURNS[0]} [chain {chain_nonce}]"),
        context=context,
        tool_additions=list(first_names),
    )
    answer = LLMMessage(
        role=MessageRole.ASSISTANT,
        content=reply.content if reply else "Hi there.",
        tool_calls=reply.tool_calls if reply else [],
        raw=reply.raw if reply else [],
        wire=reply.wire if reply else "",
    )
    user2 = LLMMessage(
        role=MessageRole.USER, content=said(CACHEPROBE_TURNS[1]), context=context, tool_additions=list(next_names)
    )

    def build(history: list[LLMMessage]) -> dict[str, Any]:
        off = chain.variant in ("off-low", "between", "effort-low")
        kwargs = provider._build_kwargs(
            history,
            kept,
            BASELINE_MODEL,
            chain.max_tokens,
            system,
            reasoning_effort="low" if off else "medium",
            thinking="disabled" if off else "adaptive",
            tool_plan=plan,
        )
        if chain.variant == "plain":
            kwargs.pop("thinking", None)
            kwargs.pop("output_config", None)
        elif chain.variant == "no-binding":
            kwargs["thinking"] = {k: v for k, v in kwargs["thinking"].items() if k != "block_binding"}
        if chain.variant == "between":
            kwargs.pop("output_config", None)
        elif chain.variant == "effort-low":
            kwargs.pop("thinking", None)
        if chain.variant not in ("r1", "off-low", "between", "effort-low"):
            kwargs["betas"] = [b for b in kwargs.get("betas", []) if b != BINDING_BETA]
        if chain.blocks == "last":  # the context block moves behind the text
            for message in kwargs["messages"]:
                content = message["content"]
                if message["role"] == "user" and isinstance(content, list) and len(content) == 2:
                    message["content"] = [content[1], content[0]]
        return kwargs

    first, second = build([user1]), build([user1, answer, user2])
    if chain.marker == "addition":
        additions = next(m for m in second["messages"] if m["role"] == "system")
        additions["content"][-1]["cache_control"] = {"type": "ephemeral"}
    elif chain.marker == "context":
        for request in (first, second):  # the context block of the first user message, in A and in B alike
            next(b for b in request["messages"][0]["content"] if b["text"] == CACHEPROBE_CONTEXT)["cache_control"] = {
                "type": "ephemeral"
            }
    for request in (first, second):
        if (count := _breakpoints(request)) > CACHEPROBE_MAX_BREAKPOINTS:
            raise BaselineRefused(f"a probe request would carry {count} cache breakpoints; the API allows 4")
    return first, second


def _layout_line(layout: dict[str, Any]) -> str:
    """A layout on one line: the messages as role[type:count ...], the tools, the markers. No text."""
    messages = ", ".join(
        f"{m['role']}[{' '.join(f'{kind}:{count}' for kind, count in m['blocks'])}]" for m in layout["messages"]
    )
    marked = ", ".join(
        f"tool {t['index']}{' (deferred)' if t['deferred'] else ''}={t['cache_control']}"
        for t in layout["tools"]["marked"]
    )
    system = ", ".join(str(b["cache_control"]) for b in layout["system"])
    sizes = ", ".join(
        f"{i}:{'+'.join(map(str, m['chars']))}" for i, m in enumerate(layout["messages"]) if m["role"] == "user"
    )
    return (
        f"messages: {messages}; tools: {layout['tools']['declared']} declared, {layout['tools']['deferred']} deferred; "
        f"markers: {marked or '-'}; system={system}; top-level={layout['cache_control']}; user text sizes: {sizes}"
    )


def _params_line(kwargs: dict[str, Any]) -> str:
    """A request's parameters apart from its content: what the thinking, effort and binding settings made of it."""
    effort = (kwargs.get("output_config") or {}).get("effort", "-")
    return (
        f"max_tokens={kwargs['max_tokens']} model={kwargs['model']} thinking={kwargs.get('thinking', '-')} "
        f"effort={effort} betas={kwargs.get('betas', [])}"
    )


@dataclass(frozen=True)
class ProbeChain:
    """What a chain of the cache probe tests: its request parameters, the layout of its user messages and where its
    explicit cache marker goes (see CACHEPROBE_CHAIN_SPECS)."""

    name: str
    label: str
    variant: str = "plain"
    blocks: str = "two"
    marker: str = ""
    max_tokens: int = CACHEPROBE_MAX_TOKENS


def cache_probe_chains(names: Sequence[str] = CACHEPROBE_DEFAULT_CHAINS) -> list[ProbeChain]:
    """The chains called `names`, in that order; an unknown or a repeated name is an error (a chain run twice would send
    its requests twice, and the plan and the ceiling count each chain once)."""
    known = {spec[0]: ProbeChain(*spec) for spec in CACHEPROBE_CHAIN_SPECS}
    if unknown := [n for n in names if n not in known]:
        raise ValueError(f"unknown chain(s) {', '.join(unknown)}; known: {', '.join(known)}")
    if repeated := sorted({n for n in names if names.count(n) > 1}):
        raise ValueError(f"repeated chain(s) {', '.join(repeated)}")
    return [known[n] for n in names]


def cache_probe_plan(settings: Settings, chains: Sequence[ProbeChain]) -> list[PlannedRequest]:
    """Every request a live probe sends, in order: for each chain's A and B the free token count of its prompt (the
    gate counts it as a request) and then the paid request."""
    target = f"{settings.default_provider}:{BASELINE_MODEL}"
    planned: list[PlannedRequest] = []
    for chain in chains:
        effort = {"plain": "-", "off-low": "low", "between": "-", "effort-low": "low"}.get(chain.variant, "medium")
        thinking = {"plain": "-", "off-low": "disabled", "between": "disabled", "effort-low": "-"}.get(
            chain.variant, "adaptive"
        )
        for part in ("A", "B"):
            name = f"{chain.name}-{part}"
            planned.append(
                PlannedRequest(
                    target, f"cache-probe/precount-{name}", BASELINE_MODEL, 0, effort, thinking, False, "count_tokens"
                )
            )
            planned.append(
                PlannedRequest(target, f"cache-probe/{name}", BASELINE_MODEL, chain.max_tokens, effort, thinking, False)
            )
    return planned


async def run_cache_probe(
    provider: AnthropicCompatibleProvider,
    settings: Settings,
    *,
    gate: RequestGate,
    prices: PriceTable,
    nonces: Sequence[str],
    chains: Sequence[ProbeChain] = (),
    prefix: str = "full",
    emit: Callable[[str], object] = print,
) -> CacheProbe:
    """Chains of two requests, A then B, usage only. With the full prefix `nonces` is one prefix nonce, on the first
    core tool of every request (the whole probe starts cold and the chains share one tools + system prefix), then one
    per chain in the first user message (each chain's own tail is new to the cache). With the small prefix every
    chain writes a prefix of its own (its nonce is also on its first core tool): chains with other request parameters
    cannot be relied on to read each other's prefix. B follows A through the reply A returned, sent back as Pincer
    stores it. Before each request its prompt is counted (free) and the gate admits it only if the spend so far plus
    its worst case fits under the cap."""
    small = prefix == "small"
    chains = chains or cache_probe_chains()
    base = _cacheprobe_registry(prefix)
    first_core = [base[0]["name"]]
    shared = mark_nonce(base, nonces[0], first_core)
    probe = CacheProbe()
    for chain in chains:  # a request over the breakpoint limit: nothing is sent
        _chain_requests(provider, shared, chain_nonce=nonces[1], chain=chain, reply=None, prefix=prefix)
    with capture_requests(gate, "anthropic", prices) as calls:
        for index, chain in enumerate(chains):
            name, label = chain.name, chain.label
            chain_nonce = nonces[1 + index]
            registry = mark_nonce(base, chain_nonce, first_core) if small else shared
            first, _ = _chain_requests(
                provider, registry, chain_nonce=chain_nonce, chain=chain, reply=None, prefix=prefix
            )
            records: list[RequestRecord] = []
            reply: LLMResponse | None = None
            for part in ("A", "B"):
                if part == "B":
                    _, second = _chain_requests(
                        provider, registry, chain_nonce=chain_nonce, chain=chain, reply=reply, prefix=prefix
                    )
                request = first if part == "A" else second
                try:
                    gate.admit()  # the free count of the prompt is a request of the plan
                    tokens = await _count_prompt(provider, request)
                    gate.check(
                        worst_case_usd(
                            prices,
                            BASELINE_MODEL,
                            prompt_tokens=tokens,
                            max_tokens=chain.max_tokens,
                            ttl=settings.prompt_cache_ttl,
                        )
                    )
                    message = await provider._call_with_retry(request)
                except LiveLimitReached as e:
                    probe.refused = str(e)
                    return probe
                except anthropic.APIStatusError as e:
                    if part == "A":
                        probe.invalid = f"chain {name} request A was refused: {_api_error(e)}"
                        return probe
                    emit(f"chain {name} request B: REJECTED {_api_error(e)}")
                    probe.chains.append(CacheChain(name, label, records[0], None, _api_error(e)))
                    break
                reply = provider._parse_response(message)
                reply.wire = wire_tag("anthropic", BASELINE_MODEL)
                record = _record(1 if part == "A" else 2, calls[-1], "anthropic", prices)
                records.append(record)
                u = record.usage
                emit(
                    f"chain {name} request {part}: read={u.cache_read_tokens} write5m={u.cache_write_5m_tokens} "
                    f"write1h={u.cache_write_1h_tokens} uncached={u.input_tokens} prompt={u.prompt_tokens} "
                    f"cost=${record.cost_usd:.6f}"
                )
                writes = u.cache_write_5m_tokens + u.cache_write_1h_tokens
                if part == "A" and (index == 0 or small) and (u.cache_read_tokens != 0 or not writes):
                    probe.invalid = (
                        f"chain {name} request A was not a cold start: it wrote {writes} tokens and read "
                        f"{u.cache_read_tokens}"
                    )
                    return probe
            else:
                probe.chains.append(CacheChain(name, label, records[0], records[1]))
    return probe


async def _count_prompt(provider: AnthropicCompatibleProvider, request: dict[str, Any]) -> int:
    """The prompt tokens of a request, from the API's free token counter (the same betas, tools, system and messages;
    the thinking and effort settings do not change a count)."""
    body = {k: request[k] for k in ("model", "messages", "system", "tools") if k in request}
    betas = request.get("betas")
    if betas:
        return int((await provider._client.beta.messages.count_tokens(betas=list(betas), **body)).input_tokens)
    return int((await provider._client.messages.count_tokens(**body)).input_tokens)


def cache_probe_notes(probe: CacheProbe) -> list[str]:
    """One line per chain: what B read, wrote and left unread of A's prompt."""
    lines = []
    for chain in probe.chains:
        if chain.b is None:
            lines.append(f"chain {chain.name} ({chain.label}): B was REJECTED: {chain.error}")
            continue
        u = chain.b.usage
        verdict = "read through A's addition" if chain.read_through_addition else "did NOT read through A's addition"
        lines.append(
            f"chain {chain.name} ({chain.label}): B read {u.cache_read_tokens} of A's {chain.a.usage.prompt_tokens} "
            f"tokens (unread {chain.unread}), wrote {u.cache_write_5m_tokens} at 5m and {u.cache_write_1h_tokens} at "
            f"1h, uncached {u.input_tokens}, thinking blocks A {chain.a.thinking_blocks} / "
            f"B {chain.b.thinking_blocks}, dropped by the API {chain.b.thinking_dropped}: {verdict}"
        )
    return lines


def save_cache_probe(probe: CacheProbe, meta: dict[str, Any], out_dir: Path, settings: Settings) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"cache-probe-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    document = {
        "meta": meta,
        "verdict": probe.verdict,
        "invalid": probe.invalid,
        "refused": probe.refused,
        "chains": [
            {
                "name": c.name,
                "label": c.label,
                "a_prompt": c.a.usage.prompt_tokens,
                "b_read": c.b.usage.cache_read_tokens if c.b else 0,
                "unread": c.unread,
                "error": c.error,
                "read_through_addition": c.read_through_addition,
                "requests": [asdict(r) for r in (c.a, c.b) if r is not None],
            }
            for c in probe.chains
        ],
        "total_cost": sum(r.cost_usd for c in probe.chains for r in (c.a, c.b) if r is not None),
    }
    write_json(path, document, settings)
    return path


async def cache_probe_layouts(
    provider: AnthropicCompatibleProvider,
    chains: Sequence[ProbeChain],
    prices: PriceTable,
    prefix: str = "full",
    ttl: str = "1h",
    *,
    count: bool = True,
) -> tuple[list[str], float | None]:
    """What every request of the probe would be, built the way a live run builds it and not sent: its layout and
    parameters and, when `count` is set, its prompt tokens (the API's free counter: a network call) and its worst
    case. Also the sum of the worst cases: the most the probe could cost if every request wrote its whole prompt and
    used every reply token it allows (None when nothing was counted)."""
    base = _cacheprobe_registry(prefix)
    registry = mark_nonce(base, "0" * 16, [base[0]["name"]])
    lines: list[str] = []
    total = 0.0
    for chain in chains:
        first, second = _chain_requests(
            provider, registry, chain_nonce="0" * 16, chain=chain, reply=None, prefix=prefix
        )
        for part, request in (("A", first), ("B", second)):
            lines.append(f"chain {chain.name} request {part}: {_layout_line(_layout(request))}")
            lines.append(f"chain {chain.name} request {part}: params: {_params_line(request)}")
            if count:
                tokens = await _count_prompt(provider, request)
                worst = worst_case_usd(
                    prices, BASELINE_MODEL, prompt_tokens=tokens, max_tokens=chain.max_tokens, ttl=ttl
                )
                total += worst
                lines.append(f"chain {chain.name} request {part}: {tokens} prompt tokens, worst case ${worst:.4f}")
    return lines, total if count else None


def _cache_probe_main(args: argparse.Namespace, settings: Settings, build: BuildFn, out_dir: Path | None) -> int:
    if problems := baseline_target_problems(settings):
        for problem in problems:
            print(f"  FAIL  cache probe target: {problem}")
        return 1
    chains = _selected_chains(args)
    prefix = args.cache_prefix or "full"
    planned = cache_probe_plan(settings, chains)
    cap = _cache_probe_cap(args)
    too_many = len(planned) > MAX_LIVE_REQUESTS
    if args.dry_run:
        code = asyncio.run(_cache_probe_dry_run(settings, build, chains, prefix, planned, cap, args.count_prompts))
        return 2 if too_many else code
    if too_many:  # before any provider is built
        print(f"Refusing to run: {_cache_probe_size(planned)}. Narrow it with --cache-chains.", file=sys.stderr)
        return 2
    assert out_dir is not None  # `_baseline_out_dir` requires it for a live run
    return asyncio.run(_cache_probe_live(settings, build, out_dir, len(planned), chains, cap, prefix))


def _cache_probe_size(planned: list[PlannedRequest]) -> str:
    """What a probe sends, by kind, against the ceiling."""
    counts = sum(r.kind == "count_tokens" for r in planned)
    return f"{len(planned)} requests ({counts} free token counts; bound: {MAX_LIVE_REQUESTS} requests)"


async def _cache_probe_dry_run(
    settings: Settings,
    build: BuildFn,
    chains: Sequence[ProbeChain],
    prefix: str,
    planned: list[PlannedRequest],
    cap: float,
    count_prompts: bool = False,
) -> int:
    """Print every request, its layout and its parameters, offline: nothing is sent, not even a free token count. With
    `count_prompts` (`--count-prompts`) also each prompt's tokens and worst case, from the API's free counter: that
    needs the key and the network, and bills nothing."""
    for request in planned:
        print(redact(_plan_line(request), settings))
    provider = build(settings, "anthropic", BASELINE_MODEL)
    try:
        lines, total = await cache_probe_layouts(
            cast("AnthropicCompatibleProvider", provider),
            chains,
            load_price_table(),
            prefix,
            settings.prompt_cache_ttl,
            count=count_prompts,
        )
    finally:
        await provider.close()
    for line in lines:
        print(line)
    worst = (
        f"the sum of the worst cases is ${total:.4f} (every prompt token written at the dearest rate of the "
        f"{settings.prompt_cache_ttl} cache, every reply token used)"
        if total is not None
        else "prompt tokens and worst cases are not counted offline (add --count-prompts for the API's free token "
        "counter: it needs the key and the network and bills nothing)"
    )
    sent = "only free token counts were sent, no billed request" if count_prompts else "nothing was sent"
    print(
        f"\n{_cache_probe_size(planned)}; cache ttl {settings.prompt_cache_ttl}, "
        f"{prefix} prefix; {worst}; the gate refuses a request whose own worst case plus the spend so far passes "
        f"${cap:.2f}; live stop at {len(planned) + BASELINE_SLACK_REQUESTS} requests; {sent}"
    )
    return 0


def _cache_probe_cap(args: argparse.Namespace) -> float:
    """The spend cap of a cache probe: `--max-cost`, else CACHEPROBE_MAX_COST_USD."""
    return float(args.max_cost) if args.max_cost is not None else CACHEPROBE_MAX_COST_USD


def _selected_chains(args: argparse.Namespace) -> list[ProbeChain]:
    return (
        cache_probe_chains([n for n in args.cache_chains.split(",") if n])
        if args.cache_chains
        else cache_probe_chains()
    )


async def _cache_probe_live(
    settings: Settings,
    build: BuildFn,
    out_dir: Path,
    planned: int,
    chains: Sequence[ProbeChain],
    cap: float,
    prefix: str = "full",
) -> int:
    provider = build(settings, "anthropic", BASELINE_MODEL)
    # the prefix nonce, then one per chain, all the same length: the same tokens, a different cache key
    nonces = tuple(secrets.token_hex(8) for _ in range(1 + len(chains)))
    try:
        probe = await run_cache_probe(
            cast("AnthropicCompatibleProvider", provider),
            settings,
            gate=RequestGate(planned + BASELINE_SLACK_REQUESTS, cap),
            prices=load_price_table(),
            nonces=nonces,
            chains=chains,
            prefix=prefix,
            emit=lambda line: print(redact(line, settings)),
        )
    finally:
        await provider.close()
    meta = {
        "model": BASELINE_MODEL,
        "chains": [f"{c.name}:{c.variant}:{c.blocks}:{c.marker or '-'}" for c in chains],
        "prompt_cache_ttl": settings.prompt_cache_ttl,
        "prefix": prefix,
        "nonces": nonces,
        "source": source_state(Path(__file__).resolve().parents[1]),
    }
    for line in cache_probe_notes(probe):
        print(redact(line, settings))
    why = f" ({probe.invalid or probe.refused})" if probe.invalid or probe.refused else ""
    print(redact(f"cache probe: {probe.verdict}{why}", settings))
    print(f"saved: {save_cache_probe(probe, meta, out_dir, settings)}")
    return probe.exit_code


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
    write_json(path, document, settings)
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
        "failover_disabled": list(getattr(args, "failover_disabled", ())),
        "max_tokens": PROBE_MAX_TOKENS,
        "count_only": args.count_only,
        "added_tool": added,
        "source": source_state(Path(__file__).resolve().parents[1]),
    }
    for line in render_probe(probe, meta):
        print(redact(line, settings))
    print(f"saved: {save_probe(probe, meta, out_dir, settings)}")
    return probe.exit_code


def _metered_run(
    settings: Settings,
    targets: list[tuple[str, str]],
    voice: tuple[str, str] | None,
    switch: tuple[str, str] | None,
    openai: list[tuple[str, str]],
    only: frozenset[str],
    build: BuildFn,
) -> int:
    """`run`, with its Anthropic requests priced and capped (`SMOKE_MAX_COST_USD`) and the spend printed; the
    OpenAI-wire requests are not metered. Without a price table the run goes on, and says so."""

    def go() -> int:
        return asyncio.run(run(settings, targets, voice=voice, switch=switch, openai=openai, only=only, build=build))

    try:
        prices = load_price_table()
    except PricingError:
        failures = go()
        print("unmetered: the price table could not be loaded, so the spend of this run is not known")
        return failures
    gate = RequestGate(MAX_LIVE_REQUESTS, SMOKE_MAX_COST_USD)
    with meter_requests(gate, prices):
        failures = go()
    print(
        f"spent ${gate.spent:.6f} on {gate.sent} Anthropic request(s) (cap ${SMOKE_MAX_COST_USD:.2f}); "
        "OpenAI-wire requests are not metered"
        + (f"; {gate.unpriced} request(s) have no price" if gate.unpriced else "")
    )
    return failures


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
        "--compaction-pair",
        action="store_true",
        help=f"live: a deferred conversation on {BASELINE_MODEL}, a server compaction, and the request after it, "
        "which carries our re-surfacing addition: does the API accept it beside the block's tool_changes "
        "(needs --out-dir, PINCER_REASONING_EFFORT=high and a low PINCER_COMPACT_AT_TOKENS)",
    )
    ap.add_argument(
        "--cache-probe",
        action="store_true",
        help=f"live, about $0.09: three chains of two requests on {BASELINE_MODEL} (usage only): is a tool addition "
        "read back from the prompt cache when an assistant reply follows it? R1's shape, a control without the new "
        "trailing addition, and one explicit marker on the last block of the first addition (needs --out-dir)",
    )
    ap.add_argument(
        "--cache-chains",
        metavar="NAMES",
        help="with --cache-probe: the chains to run, each at most once, comma-separated (default: "
        f"{','.join(CACHEPROBE_DEFAULT_CHAINS)}; known: {','.join(spec[0] for spec in CACHEPROBE_CHAIN_SPECS)}). "
        f"A chain is 2 paid requests and 2 free token counts, and all of them count against the "
        f"{MAX_LIVE_REQUESTS}-request ceiling",
    )
    ap.add_argument(
        "--cache-prefix",
        choices=("full", "small"),
        help="with --cache-probe: 'full' (about 9,700 tokens of tools and system prompt, one prefix shared by all "
        "chains; the default) or 'small' (about 1,500 tokens, a prefix of its own for each chain)",
    )
    ap.add_argument(
        "--count-prompts",
        action="store_true",
        help="with --cache-probe --dry-run: also ask the API's free token counter for the prompt of every planned "
        "request and print its worst case (needs the key and network; no billed request is sent). Without it the dry "
        "run is offline",
    )
    ap.add_argument(
        "--rejection-probe",
        action="store_true",
        help=f"live, a few cents: six one-token requests on {BASELINE_MODEL} (a control the API must take, and five "
        "ways of getting tool changes wrong) to record Anthropic's own wording of each refusal and what Pincer "
        "would learn from it (needs --out-dir)",
    )
    ap.add_argument(
        "--selection-check",
        action="store_true",
        help="no API call: start the MCP servers, wait for the tool index, and say what turn 1 and the topic-change "
        "turn of the cost baseline would be offered (needs --out-dir)",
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
        "--turns",
        type=int,
        metavar="N",
        help=f"with --cost-baseline: only the first N of the {len(BASELINE_TURNS)} turns (default: all)",
    )
    ap.add_argument(
        "--script",
        choices=sorted(SCRIPTS),
        help="with --cost-baseline or --selection-check: the conversation to run. 'lviv' (default) is the 5-turn "
        "script the baselines were taken with; 'weather' is five turns on one topic (the weather in Kyiv), run with a "
        "worst-case gate and judged against nothing",
    )
    ap.add_argument(
        "--compare",
        metavar="BASELINE.json",
        help="with --cost-baseline: an absolute path to an earlier baseline's JSON; the run is judged against it "
        "(the targets of D7) and its spend capped at the final measurement's cap",
    )
    ap.add_argument(
        "--max-cost",
        type=float,
        metavar="USD",
        help="with --cost-baseline: the spend cap of a live run (default: the final measurement's cap with "
        "--compare, else the baseline's)",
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
    if (args.turns is not None or args.compare) and not args.cost_baseline:
        ap.error("--turns and --compare go with --cost-baseline")
    if args.script and not (args.cost_baseline or args.selection_check):
        ap.error("--script goes with --cost-baseline or --selection-check")
    if args.script == "weather" and args.compare:
        ap.error("--script weather judges no target of D7: not together with --compare")
    if args.max_cost is not None and not (args.cost_baseline or args.cache_probe):
        ap.error("--max-cost goes with --cost-baseline or --cache-probe")
    if args.turns is not None and not 1 <= args.turns <= len(BASELINE_TURNS):
        ap.error(f"--turns must be between 1 and {len(BASELINE_TURNS)}")
    if args.count_prompts and not (args.cache_probe and args.dry_run):
        ap.error("--count-prompts goes with --cache-probe --dry-run (a live run counts every prompt itself)")
    if args.cache_prefix and not args.cache_probe:
        ap.error("--cache-prefix goes with --cache-probe")
    if args.cache_chains:
        if not args.cache_probe:
            ap.error("--cache-chains goes with --cache-probe")
        try:
            cache_probe_chains([n for n in args.cache_chains.split(",") if n])
        except ValueError as e:
            ap.error(f"--cache-chains: {e}")
    if (args.compaction_pair or args.rejection_probe or args.cache_probe) and (
        args.cost_baseline or args.census or args.selection_check or args.deferred_probe
    ):
        ap.error("--compaction-pair, --rejection-probe and --cache-probe are measurements of their own: not together")
    reference = _load_reference(ap, args.compare) if args.compare else None
    out_dir = _baseline_out_dir(ap, args)
    if out_dir is not None:
        isolate_environment(out_dir)  # before Settings reads the environment
        if args.compaction_pair:
            os.environ["PINCER_MAX_TOKENS"] = str(PAIR_MAX_TOKENS)  # one reply, summary included, stays cheap
        elif args.script:
            os.environ["PINCER_MAX_TOKENS"] = str(SCRIPTS[args.script].max_tokens)
    settings = settings or Settings()  # type: ignore[call-arg]
    if args.cost_baseline or args.compaction_pair or args.deferred_probe:
        # These runs price Anthropic's requests only: a failover to another provider would send a paid request the run
        # neither counts nor prices, and later Anthropic requests could still make the run look valid. The settings held
        # here drop it, and `build_real_core` drops it where the router reads it (`without_failover`: the router calls
        # `get_settings()` itself, so these settings alone would not reach it).
        args.failover_disabled = tuple(settings.fallback_providers)
        settings = settings.model_copy(update={"fallback_providers": []})
    if args.deferred_probe:
        return _probe_main(args, settings, build, build_core or build_real_core, out_dir)
    if args.cache_probe:
        return _cache_probe_main(args, settings, build, out_dir)
    if args.rejection_probe:
        return _rejection_main(args, settings, build, out_dir)
    if args.compaction_pair:
        return _pair_main(args, settings, build_core or build_real_core, out_dir)
    if args.cost_baseline or args.census or args.selection_check:
        return _baseline_main(args, settings, build_core or build_real_core, out_dir, reference)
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

    failures = setup_failures + _metered_run(settings, targets, voice, switch, openai, only, build)
    print(f"\n{failures} check(s) failed" if failures else "\nAll checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
