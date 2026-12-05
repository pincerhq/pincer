"""Tests for the deferred-tools probe of scripts/smoke_llm.py (sdk-upgrade-deferred-tools, slice 2).

The provider is real and served by a fake transport that also answers the token counter, so nothing
reaches the network. Every assertion is on what the API would have received or on what the probe
concludes from numbers it was handed.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from anthropic_sse import ScriptedAnthropic, serve_anthropic, text, thinking, tool_use

from pincer.config import Settings
from pincer.config.pricing import PriceTable, load_price_table

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "smoke_llm.py"
_WEATHER = "openweathermap__get_current_weather"
_SYSTEM = "You are a test assistant. " * 40
_NONCE = "a1b2c3d4e5f60718"
_CONTROL_NONCE = "0f1e2d3c4b5a6978"
_REORDER_NONCE = "1a2b3c4d5e6f7089"


class NetworkUsed(AssertionError):
    pass


def _no_network(*args: Any, **kwargs: Any) -> Any:
    raise NetworkUsed("a real HTTP transport was used")


@pytest.fixture(autouse=True)
def _guard_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _no_network)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _no_network)


@pytest.fixture(autouse=True)
def _restore_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A live probe writes its isolation into os.environ; nothing of it may outlive a test."""
    for name in ("PINCER_DATABASE_URL", "PINCER_MAX_TOKENS"):
        monkeypatch.setenv(name, "placeholder")  # registers the undo, whether or not it was set before
        monkeypatch.delenv(name)


@pytest.fixture(scope="module")
def smoke() -> Any:
    spec = importlib.util.spec_from_file_location("smoke_llm_probe_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up while the script loads
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def prices(tmp_path: Path) -> PriceTable:
    """The shipped pincer.toml rates alone: the owner's pincer.local.toml never decides a test."""
    config = tmp_path / "pricing"
    config.mkdir()
    (config / "pincer.toml").write_text((_SCRIPT.parents[1] / "pincer.toml").read_text())
    return load_price_table(config)


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "telegram_bot_token": "123456:TEST",
        "anthropic_api_key": "sk-ant-test",
        "openai_api_key": "",
        "default_provider": "anthropic",
        "default_model": "claude-sonnet-5-5",
        "anthropic_model": "claude-sonnet-5-5",
        "summary_model": "claude-haiku-5-5",
        "reasoning_effort": "",
        "thinking": "",
        "voice_turn_model": "",
        "memory_mcp_server": "memory",
    }
    return Settings(_env_file=None, **{**base, **overrides})  # type: ignore[call-arg]


def _usage(w5: int = 0, w1: int = 0, read: int = 0, out: int = 5, uncached: int = 10) -> dict[str, Any]:
    return {
        "input_tokens": uncached,
        "cache_creation_input_tokens": w5 + w1,
        "cache_creation": {"ephemeral_5m_input_tokens": w5, "ephemeral_1h_input_tokens": w1},
        "cache_read_input_tokens": read,
        "output_tokens": out,
    }


def _schema(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "description": f"Does {name}.",
        "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
    }


# tools[0] is NOT a core tool (the nonce has to find the first core one) and neither is the last (the breakpoint)
_SCHEMAS = [
    _schema(n) for n in ("websearch__search", "file_read", "slack__post", "memory__recall", "make_call", _WEATHER)
]
_CORE = ("file_read", "memory__recall", "make_call")
_DEFERRED = ("websearch__search", "slack__post", _WEATHER)

_THOUGHT = thinking("Weigh the three stops.", "SIG-1")
_DROPPED = {
    "input_transformations": [
        {"type": "thinking_dropped", "path": "messages.1.content.0", "reason": "prefix_binding_mismatch"}
    ]
}
# B1 writes the deferred prefix; B2 reads all of it back and writes the new turn; B3 reads B2's whole prompt
_B1 = ([_THOUGHT, text("A, B, C.")], "end_turn", _usage(w1=900, w5=100, read=0, out=80, uncached=5))
_B2 = (
    [_THOUGHT, tool_use("tu_1", _WEATHER, {"city": "Kyiv"})],
    "tool_use",
    _usage(w5=200, read=1000, out=60, uncached=10),
)
_B3 = ([text("4C and rain.")], "end_turn", _usage(w5=150, read=1200, out=40, uncached=8))
# the control writes its list, then a tools[] edit writes it all again and the API drops the thinking
_C1 = ([_THOUGHT, text("A, B, C.")], "end_turn", _usage(w1=700, w5=100, read=0, out=80, uncached=5))
_C2 = ([_THOUGHT, text("Kyiv is cold.")], "end_turn", _usage(w1=750, w5=150, read=0, out=70, uncached=8), _DROPPED)
# the deferred-breakpoint arm: D1 writes its own prefix, D2 reads all of it back
_D1 = ([_THOUGHT, text("A, B, C.")], "end_turn", _usage(w1=900, w5=100, read=0, out=80, uncached=5))
_D2 = ([text("Kavy.")], "end_turn", _usage(w5=60, read=1000, out=20, uncached=8))
_PAID = [_B1, _B2, _B3, _C1, _C2, _D1, _D2]


def probe_tokens(body: dict[str, Any], lenient: bool = False) -> int | None:
    """What the fake token counter answers: deferred tools are not counted, an addition counts a little.
    None for a body the real API refuses: an addition that names a tool that was never declared."""
    tools = body.get("tools") or []
    declared = {t["name"] for t in tools}
    added = [
        block["tool"]["name"]
        for message in body["messages"]
        if message["role"] == "system"
        for block in message["content"]
        if block.get("type") == "tool_addition"
    ]
    if any(name not in declared for name in added) and not lenient:
        return None
    shown = [t for t in tools if not t.get("defer_loading")]
    overhead = 300 + sum(len(t["name"]) + len(t["description"]) for t in shown) if shown else 0
    system = sum(len(block["text"]) for block in (body.get("system") or []))
    return 50 * len(body["messages"]) + overhead + system + 30 * len(added)


class ProbeTransport:
    """Serves `/v1/messages/count_tokens` itself (recording each body and its beta header) and leaves the rest
    to the scripted API. `refuse` maps a body to an error message when the fake API would reject it."""

    def __init__(self, llm: ScriptedAnthropic, refuse: Any = None, lenient: bool = False) -> None:
        self.llm = llm
        self.lenient = lenient
        self.bodies: list[dict[str, Any]] = []
        self.betas: list[str] = []
        self.refuse = refuse

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/count_tokens"):
            return await self.llm._serve(request)
        body = json.loads(request.content)
        self.bodies.append(body)
        self.betas.append(request.headers.get("anthropic-beta", ""))
        tokens = probe_tokens(body, self.lenient)
        message = self.refuse(body, self.betas[-1]) if self.refuse else None
        if tokens is None or message:
            error = {"type": "error", "error": {"type": "invalid_request_error", "message": message or "bad body"}}
            return httpx.Response(400, json=error)
        return httpx.Response(200, json={"input_tokens": tokens})


class Run:
    """A finished probe run: the result, the scripted API (its recorded requests) and the counter's bodies."""

    def __init__(self, probe: Any, llm: ScriptedAnthropic, counting: ProbeTransport) -> None:
        self.probe, self.llm, self.counting = probe, llm, counting

    @property
    def paid(self) -> list[dict[str, Any]]:
        """The request bodies the API received, in order (B1, B2, B3, C1, C2)."""
        return self.llm.requests


async def _run(
    smoke,
    prices,
    scripted=None,
    *,
    refuse=None,
    lenient=False,
    schemas=None,
    core=_CORE,
    gate=None,
    settings=None,
    **options,
) -> Run:
    settings = settings or _settings()
    async with ScriptedAnthropic(settings, list(_PAID if scripted is None else scripted)) as llm:
        counting = ProbeTransport(llm, refuse, lenient)
        serve_anthropic(llm.provider, counting)
        probe = await smoke.run_probe(
            llm.provider,
            _SCHEMAS if schemas is None else schemas,
            _SYSTEM,
            core,
            _WEATHER,
            gate=gate or smoke.RequestGate(20, 5.0),
            nonce=_NONCE,
            control_nonce=_CONTROL_NONCE,
            reorder_nonce=_REORDER_NONCE,
            prices=prices,
            emit=lambda _line: None,
            **options,
        )
    return Run(probe, llm, counting)


def _by_name(tools: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in tools}


async def test_the_probe_sends_seven_requests_and_reports_each_one(smoke, prices):
    run = await _run(smoke, prices)

    assert [s.label for s in run.probe.steps] == ["b1", "b2", "b3", "c1", "c2", "d1", "d2"]
    assert len(run.paid) == 7  # precondition: all five reached the API
    b1 = run.probe.step("b1")
    assert (b1.record.usage.cache_write_1h_tokens, b1.record.usage.cache_write_5m_tokens) == (900, 100)
    assert b1.record.usage.cache_read_tokens == 0
    # sonnet-5-5 per MTok: input 2.0, 5m write 2.5, 1h write 4.0, read 0.1, output 10.0
    assert b1.record.cost_usd == pytest.approx((5 * 2.0 + 100 * 2.5 + 900 * 4.0 + 80 * 10.0) / 1e6)
    assert run.probe.step("b2").record.tools_called == (_WEATHER,)
    # the property that differs between the arms: the deferral flag, on exactly the non-core tools
    b_tools = _by_name(run.paid[0]["tools"])
    assert {name for name, tool in b_tools.items() if tool.get("defer_loading")} == set(_DEFERRED)
    assert not any("defer_loading" in t for t in run.paid[3]["tools"])  # the control declares nothing deferred


def _betas(llm: ScriptedAnthropic, index: int) -> set[str]:
    return set(llm.headers[index].get("anthropic-beta", "").split(","))


async def test_the_deferred_conversation_never_changes_its_declared_tools(smoke, prices):
    run = await _run(smoke, prices)

    b1, b2, b3 = run.paid[:3]
    assert len(run.paid) == 7  # precondition: the three requests of the conversation were sent
    assert b1["tools"] == b2["tools"] == b3["tools"]  # byte-identical: surfacing a tool never edits tools[]
    assert len(b1["tools"]) == len(_SCHEMAS)  # every registered tool is declared, in registry order
    assert [t["name"] for t in b1["tools"]] == [t["name"] for t in _SCHEMAS]
    assert b1["system"] == b2["system"] == b3["system"]


async def test_turn_two_surfaces_the_added_tool_by_reference_directly_after_the_user_message(smoke, prices):
    run = await _run(smoke, prices)

    b1, b2, b3 = run.paid[:3]
    assert len(b1["messages"]) == 1  # precondition: turn one carries no addition
    roles = [m["role"] for m in b2["messages"]]
    assert roles == ["user", "assistant", "user", "system"]
    assert b2["messages"][-1] == {
        "role": "system",
        "content": [{"type": "tool_addition", "tool": {"type": "tool_reference", "name": _WEATHER}}],
    }
    # turn three keeps the addition where it was and adds none; it ends on the tool result
    assert [m["role"] for m in b3["messages"]] == ["user", "assistant", "user", "system", "assistant", "user"]
    assert b3["messages"][3] == b2["messages"][3]
    assert b3["messages"][-1]["content"][0]["type"] == "tool_result"


async def test_only_the_deferred_conversation_asks_for_the_tool_changes_beta(smoke, prices):
    run = await _run(smoke, prices)

    assert len(run.paid) == 7  # precondition
    for index in (0, 1, 2, 5, 6):  # the deferred conversation and the deferred-breakpoint arm
        assert smoke.PROBE_BETA in _betas(run.llm, index)
    for index in (3, 4):
        assert smoke.PROBE_BETA not in _betas(run.llm, index)  # the control is a plain conversation
    for index in range(7):
        assert smoke.BINDING_BETA in _betas(run.llm, index)  # drops are reported on every request


@pytest.mark.parametrize("strict", [False, True])
async def test_thinking_is_on_and_a_drop_is_reported_rather_than_refused(smoke, prices, strict):
    run = await _run(smoke, prices, settings=_settings(strict_thinking_binding=strict))

    assert len(run.paid) == 7  # precondition
    for body in run.paid:
        assert body["thinking"]["type"] == "adaptive"
        assert body["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}


async def test_the_tools_breakpoint_sits_on_the_last_tool_which_is_deferred(smoke, prices):
    run = await _run(smoke, prices)

    b1 = run.paid[0]
    marked = [t["name"] for t in b1["tools"] if "cache_control" in t]
    assert marked == [_SCHEMAS[-1]["name"]]  # exactly one breakpoint, on the last declared tool
    assert _SCHEMAS[-1]["name"] not in _CORE  # precondition: that tool is deferred in this registry
    assert b1["tools"][-1]["defer_loading"] is True
    assert b1["tools"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert b1["system"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    step = run.probe.step("b1")
    assert (step.cache_control_on, step.cache_control_deferred) == (_SCHEMAS[-1]["name"], True)


async def test_the_control_edits_tools_instead_of_adding_a_message(smoke, prices):
    run = await _run(smoke, prices)

    c1, c2 = run.paid[3:5]
    core_in_order = [t["name"] for t in _SCHEMAS if t["name"] in _CORE]
    assert [t["name"] for t in c1["tools"]] == core_in_order  # list mode: only the core list
    assert [t["name"] for t in c2["tools"]] == [*core_in_order, _WEATHER]  # then the new tool is appended
    # appended, not reshuffled: the list so far is byte-identical, bar the breakpoint that moved to the new last tool
    unmarked = {k: v for k, v in c1["tools"][-1].items() if k != "cache_control"}
    assert c2["tools"][:-2] == c1["tools"][:-1]
    assert c2["tools"][-2] == unmarked
    assert [m["role"] for m in c2["messages"]] == ["user", "assistant", "user"]  # no system message at all
    assert not any("defer_loading" in t for t in c1["tools"] + c2["tools"])


def _count(run: Run, label: str) -> Any:
    return next(c for c in run.probe.counts if c.label == label)


def _count_body(run: Run, label: str) -> dict[str, Any]:
    """The body the token counter received for `label` (the counts are sent in `PROBE_COUNT_LABELS` order)."""
    return run.counting.bodies[run.probe.counts.index(_count(run, label))]


async def test_nine_free_counts_are_taken_before_anything_is_paid(smoke, prices):
    run = await _run(smoke, prices)

    assert [c.label for c in run.probe.counts] == list(smoke.PROBE_COUNT_LABELS)
    assert len(run.counting.bodies) == 9  # precondition: each count reached the counter
    assert all(c.tokens is not None and not c.error for c in run.probe.counts[:2])
    a, b, core_only = (_count_body(run, n) for n in ("a", "b", "core-only"))
    # the same one message and system prompt; what differs is only how the tools are declared
    assert [t["name"] for t in a["tools"]] == [t["name"] for t in _SCHEMAS]
    assert not any(t.get("defer_loading") for t in a["tools"])
    assert {t["name"] for t in b["tools"] if t.get("defer_loading")} == set(_DEFERRED)
    assert [t["name"] for t in core_only["tools"]] == [t["name"] for t in _SCHEMAS if t["name"] in _CORE]
    assert a["messages"] == b["messages"] == core_only["messages"]
    assert a["system"] == b["system"] == core_only["system"]
    # the fake counter does not count deferred tools: B is far below A, and equals the core-only list
    assert _count(run, "b").tokens < _count(run, "a").tokens
    assert _count(run, "core-only").tokens == _count(run, "b").tokens


async def test_each_free_count_asks_the_way_its_label_says(smoke, prices):
    run = await _run(smoke, prices)

    index = {c.label: i for i, c in enumerate(run.probe.counts)}
    assert len(run.counting.bodies) == 9  # precondition
    assert run.counting.betas[index["a"]] == ""  # the all-tools count carries no beta
    assert smoke.PROBE_BETA in run.counting.betas[index["b"]]
    # (the SDK adds its own token-counting beta to any beta count)
    new_header = set(run.counting.betas[index["b-turn2-addition"]].split(","))
    old_header = set(run.counting.betas[index["b-turn2-addition-old-header"]].split(","))
    assert smoke.PROBE_BETA in new_header and smoke.PROBE_BETA_OLD not in new_header
    assert smoke.PROBE_BETA_OLD in old_header and smoke.PROBE_BETA not in old_header
    assert run.counting.betas[index["b-no-beta"]] == ""
    plain, added = _count_body(run, "b-turn2-plain"), _count_body(run, "b-turn2-addition")
    assert plain["messages"] == added["messages"][:-1]  # the addition is the only difference
    assert added["messages"][-1] == smoke.tool_addition([_WEATHER])
    undeclared = _count_body(run, "b-turn2-undeclared")["messages"][-1]
    assert undeclared == smoke.tool_addition([smoke.PROBE_UNDECLARED_TOOL])
    # the free counts of the two turn-two bodies give the token cost of surfacing the tool
    assert (
        _count(run, "b-turn2-addition").tokens - _count(run, "b-turn2-plain").tokens == 80
    )  # the fake counter: 50 for a message, 30 for a block


# ── the checks, on numbers handed to `evaluate` (what the API would have to say for each verdict) ──


def _step(
    smoke, label, *, w1=0, w5=0, read=0, uncached=5, out=10, called=(), dropped=0, thinking=1, stop="end_turn",
    on_deferred=True,
):  # fmt: skip
    usage = smoke.TokenUsage(
        input_tokens=uncached,
        cache_write_5m_tokens=w5,
        cache_write_1h_tokens=w1,
        cache_read_tokens=read,
        output_tokens=out,
    )
    record = smoke.RequestRecord(
        turn=1, usage=usage, cost_usd=0.0, tools_called=tuple(called), stop_reason=stop, thinking_dropped=dropped,
        raw_usage={}, tools_count=6, tools_sha256="t", system_sha256="s",
    )  # fmt: skip
    transformations = [{"type": "thinking_dropped", "reason": "prefix_binding_mismatch"}] * dropped
    return smoke.ProbeStep(
        label=label, record=record, transformations=transformations, thinking_blocks=thinking, betas=(),
        tools_deferred=3, cache_control_on="last_tool", cache_control_deferred=on_deferred,
    )  # fmt: skip


def _counts(smoke, **tokens):
    return [smoke.ProbeCount(label, tokens.get(label.replace("-", "_"))) for label in smoke.PROBE_COUNT_LABELS]


def _check(checks, name):
    found = [c for c in checks if c.name == name]
    assert found, f"no check named {name!r}; got {[c.name for c in checks]}"
    return found[0]


# Slice 1's registry: 51,858 tokens with every tool declared, 9,383 with the core list alone
_REAL = {"a": 51_860, "b": 9_410, "core_only": 9_400}


@pytest.mark.parametrize(
    ("b1_prompt", "verdict"),
    [
        (9_420, True),  # deferred definitions are not billed: 42,440 of the 42,460 tokens saved
        (51_870, False),  # deferral changed nothing: billed like the all-tools request
        (30_000, False),  # about half the definitions were still billed
    ],
)
def test_the_billing_check_compares_what_deferral_saved_with_what_the_definitions_add(smoke, b1_prompt, verdict):
    b1 = _step(smoke, "b1", w1=b1_prompt - 105, w5=100)

    check = _check(smoke.evaluate(_counts(smoke, **_REAL), [b1], _WEATHER), "billing")

    assert b1.prompt_tokens == b1_prompt  # precondition: the step carries the prompt the table says
    assert check.passed is verdict
    assert str(b1_prompt) in check.detail and "51860" in check.detail.replace(",", "")  # both numbers are shown


def test_the_billing_check_is_undecided_when_nothing_can_be_compared(smoke):
    b1 = _step(smoke, "b1", w1=9_300, w5=100)
    nothing_deferred = {"a": 9_400, "b": 9_410, "core_only": 9_400}  # the all-tools count equals the core-only one

    assert _check(smoke.evaluate(_counts(smoke, **nothing_deferred), [b1], _WEATHER), "billing").passed is None
    no_count = {"b": 9_410, "core_only": 9_400}  # the free count of A was refused
    assert _check(smoke.evaluate(_counts(smoke, **no_count), [b1], _WEATHER), "billing").passed is None


def _passing(smoke, **replace):
    """B1-B3 and C1-C2 as a deferral that works would measure them: B2 reads all of B1's prompt (9,420), B3 reads
    B2's, the control's tools[] edit rewrites everything and the API drops its thinking."""
    steps = {
        "b1": _step(smoke, "b1", w1=9_300, w5=100, uncached=20),
        "b2": _step(smoke, "b2", read=9_400, w5=300, uncached=10, called=(_WEATHER,)),
        "b3": _step(smoke, "b3", read=9_700, w5=200, uncached=10),
        "c1": _step(smoke, "c1", w1=9_300, w5=100, uncached=20),
        "c2": _step(smoke, "c2", w1=9_350, w5=150, uncached=10, dropped=1),
        "d1": _step(smoke, "d1", w1=9_300, w5=100, uncached=20, on_deferred=True),
        "d2": _step(smoke, "d2", read=9_400, w5=60, uncached=8),
    }
    steps.update(replace)
    return [steps[label] for label in smoke.PROBE_PAID_LABELS if steps[label] is not None]


class Verdicts(dict):
    def __missing__(self, name):
        raise AssertionError(f"no check named {name!r}; got {list(self)}")


def _verdicts(smoke, steps, counts=None):
    return Verdicts({c.name: c for c in smoke.evaluate(counts or _counts(smoke, **_REAL), steps, _WEATHER)})


def test_a_deferral_that_works_passes_every_decisive_check(smoke):
    checks = _verdicts(smoke, _passing(smoke))

    expected = {"billing", "reads", "drops", "tool", "turn three", "layout", "control"}
    assert expected <= set(checks), f"missing checks: {sorted(expected - set(checks))}"
    assert [c.name for c in checks.values() if c.decisive and c.passed is not True] == []


@pytest.mark.parametrize(
    ("read", "verdict"),
    [
        (9_400, True),  # B1's prompt is 9,420: 20 tokens short of all of it is within the uncached-tail slack
        (9_356, True),  # exactly the slack (64) below the prompt
        (9_355, False),  # one token past it
        (5_000, False),  # the system prompt and what follows were written again: only the tools were read
        (0, False),  # nothing read: the whole prefix was written again
    ],
)
def test_turn_two_must_read_turn_ones_whole_prompt(smoke, read, verdict):
    b2 = _step(smoke, "b2", read=read, w5=300, uncached=10, called=(_WEATHER,))

    check = _verdicts(smoke, _passing(smoke, b2=b2))["reads"]

    assert _passing(smoke)[0].prompt_tokens == 9_420  # precondition: the prompt the table is written against
    assert check.passed is verdict
    assert "9420" in check.detail.replace(",", "") and str(read) in check.detail.replace(",", "")


@pytest.mark.parametrize(
    ("replace", "expected"),
    [
        ({}, True),
        ({"b2": "dropped"}, False),  # the API dropped a thinking block when the tool was surfaced
        ({"b3": "dropped"}, False),  # or later, in the tool loop that follows
    ],
)
def test_a_dropped_thinking_block_in_the_conversation_fails_the_check(smoke, replace, expected):
    swaps = {}
    if replace.get("b2"):
        swaps["b2"] = _step(smoke, "b2", read=9_400, w5=300, uncached=10, called=(_WEATHER,), dropped=1)
    if replace.get("b3"):
        swaps["b3"] = _step(smoke, "b3", read=9_700, w5=200, uncached=10, dropped=1)

    check = _verdicts(smoke, _passing(smoke, **swaps))["drops"]

    assert check.passed is expected


def test_zero_drops_prove_nothing_when_the_control_could_not_see_a_drop_either(smoke):
    blind_control = _step(smoke, "c2", w1=9_350, w5=150, uncached=10, dropped=0)  # wrote everything, reported no drop

    checks = _verdicts(smoke, _passing(smoke, c2=blind_control))

    assert checks["drops"].passed is None  # B2 and B3 report 0, but the instrument never reported anything
    assert "undecided" in checks["drops"].detail
    assert checks["drop channel"].passed is False and checks["drop channel"].decisive is False


def test_the_added_tool_must_be_called_on_turn_two(smoke):
    b2 = _step(smoke, "b2", read=9_400, w5=300, uncached=10, called=())  # the model answered without the tool

    assert _verdicts(smoke, _passing(smoke, b2=b2))["tool"].passed is False
    wrong = _step(smoke, "b2", read=9_400, w5=300, uncached=10, called=("file_read",))
    assert _verdicts(smoke, _passing(smoke, b2=wrong))["tool"].passed is False


@pytest.mark.parametrize(
    ("b3", "verdict"),
    [
        (dict(read=9_700, w5=200), True),
        (dict(read=9_639, w5=200), False),  # reads less than turn two read plus 80% of what it wrote (9,640)
        (dict(read=9_700, w5=1_501), False),  # writes more than the ceiling: the prefix was not read
        (None, None),  # turn three was never sent (turn two called no tool)
    ],
)
def test_turn_three_keeps_the_cache_that_turn_two_built(smoke, b3, verdict):
    step = None if b3 is None else _step(smoke, "b3", uncached=10, **b3)

    assert _verdicts(smoke, _passing(smoke, b3=step))["turn three"].passed is verdict


def test_the_layout_check_decides_on_read_back_whichever_tool_carries_the_breakpoint(smoke):
    on_core = _step(smoke, "b1", w1=9_300, w5=100, uncached=20, on_deferred=False)

    on_deferred = _verdicts(smoke, _passing(smoke))["layout"]
    assert on_deferred.passed is True and "deferred" in on_deferred.detail
    core = _verdicts(smoke, _passing(smoke, b1=on_core))["layout"]
    # production order puts a core tool last: that layout is read back, and the other case is the arm's job
    assert core.passed is True and "core tool" in core.detail and "last_tool" in core.detail
    unread = _step(smoke, "b2", read=0, w5=9_500, uncached=10, called=(_WEATHER,))
    assert _verdicts(smoke, _passing(smoke, b2=unread))["layout"].passed is False  # accepted, but not cached


@pytest.mark.parametrize(
    ("d1", "d2", "verdict", "needle"),
    [
        (dict(w1=9_300, w5=100), dict(read=9_400, w5=60), True, "read back"),
        (dict(w1=9_300, w5=100), dict(read=0, w5=9_500), False, "does not cache"),  # accepted but never read
        (dict(w1=9_300, w5=100), dict(read=9_355, w5=60), False, "does not cache"),  # one token past the slack
        (dict(w1=9_300, w5=100), dict(read=9_356, w5=60), True, "read back"),
        (None, None, None, "not run"),  # the arm was never sent
    ],
)
def test_a_breakpoint_on_a_deferred_tool_must_be_read_back_too(smoke, d1, d2, verdict, needle):
    steps = {"d1": None, "d2": None}
    if d1 is not None:
        steps = {"d1": _step(smoke, "d1", uncached=20, **d1), "d2": _step(smoke, "d2", uncached=8, **d2)}

    check = _verdicts(smoke, _passing(smoke, **steps))["layout"]

    assert _passing(smoke)[-2].prompt_tokens == 9_420  # precondition: D1's prompt, the table is written against it
    assert check.passed is verdict and needle in check.detail


def test_the_arms_breakpoint_counts_only_when_it_really_sat_on_a_deferred_tool(smoke):
    on_core = _step(smoke, "d1", w1=9_300, w5=100, uncached=20, on_deferred=False)

    check = _verdicts(smoke, _passing(smoke, d1=on_core))["layout"]

    assert check.passed is None and "not on a deferred tool" in check.detail  # nothing was exercised


@pytest.mark.parametrize(("reordered", "verdict"), [(9_427, True), (9_428, False)])
def test_reordering_the_tools_is_reported_to_leave_the_token_count_alone(smoke, reordered, verdict):
    counts = _counts(smoke, **{**_REAL, "b": 9_427, "b_reordered": reordered})

    check = _verdicts(smoke, _passing(smoke), counts)["reordering"]

    assert check.passed is verdict and check.decisive is False


@pytest.mark.parametrize(
    ("c2", "verdict"),
    [
        (dict(w1=9_350, w5=150, dropped=1), True),  # rewritten and dropped
        (dict(w1=9_350, w5=150, dropped=0), True),  # rewritten
        (dict(read=9_400, w5=300, dropped=1), True),  # read as before, but the API dropped the thinking
        (dict(read=9_400, w5=300, dropped=0), False),  # nothing happened: the probe could not have failed
    ],
)
def test_the_control_has_to_show_the_edit_costing_something(smoke, c2, verdict):
    step = _step(smoke, "c2", uncached=10, **c2)

    check = _verdicts(smoke, _passing(smoke, c2=step))["control"]

    assert check.passed is verdict


@pytest.mark.parametrize(
    ("counted_b", "verdict"),
    [
        (9_410, True),  # the free count of B is within 2% of what B1 was billed (9,420): counting models deferral
        (51_870, False),  # the free count still includes the definitions: it cannot stand in for the bill
    ],
)
def test_it_is_reported_whether_the_free_count_models_deferral_but_it_never_decides_the_verdict(
    smoke, counted_b, verdict
):
    counts = _counts(smoke, **{**_REAL, "b": counted_b})

    check = _verdicts(smoke, _passing(smoke), counts)["count models deferral"]

    assert check.passed is verdict
    assert check.decisive is False


# ── the run: what it concludes, and when it stops ──


@pytest.fixture(autouse=True)
def _forget_learned_capabilities():
    from pincer.llm.capabilities import SWITCHES

    SWITCHES.reset()
    yield
    SWITCHES.reset()


def _decisive(probe):
    return [c for c in probe.checks if c.decisive]


async def test_a_deferral_that_works_ends_in_a_pass(smoke, prices):
    run = await _run(smoke, prices)

    assert len(run.paid) == 7  # precondition: the whole probe ran
    assert [(c.name, c.passed) for c in _decisive(run.probe) if c.passed is not True] == []
    assert (run.probe.invalid, run.probe.rejected, run.probe.refused) == ("", "", "")
    assert run.probe.verdict == "PASS"
    assert run.probe.exit_code == 0


_WARM_B1 = ([_THOUGHT, text("A, B, C.")], "end_turn", _usage(w1=100, read=900, out=80, uncached=5))
_WARM_C1 = ([_THOUGHT, text("A, B, C.")], "end_turn", _usage(read=800, out=80, uncached=5))
_NOT_CACHED = ([_THOUGHT, text("A, B, C.")], "end_turn", _usage(out=80, uncached=805))


@pytest.mark.parametrize(
    ("scripted", "label", "sent"),
    [
        ([_WARM_B1], "b1", 1),  # part of B's prefix was read: another run's cache was warm
        ([_NOT_CACHED], "b1", 1),  # nothing written: caching is off
        ([_B1, _B2, _B3, _WARM_C1], "c1", 4),  # the control's start was warm
    ],
)
async def test_a_first_request_that_did_not_start_cold_voids_the_run(smoke, prices, scripted, label, sent):
    run = await _run(smoke, prices, scripted)

    assert len(run.paid) == sent  # nothing was sent after the request that voided the run
    assert run.probe.verdict == "INVALID" and run.probe.exit_code == 1
    assert label in run.probe.invalid and "cold" in run.probe.invalid
    assert run.probe.steps[-1].label == label  # the voiding request is still reported


_NO_THINKING_B1 = ([text("A, B, C.")], "end_turn", _usage(w1=900, w5=100, out=80, uncached=5))
_NO_THINKING_C1 = ([text("A, B, C.")], "end_turn", _usage(w1=700, w5=100, out=80, uncached=5))


@pytest.mark.parametrize(
    ("scripted", "label", "sent"),
    [([_NO_THINKING_B1], "b1", 1), ([_B1, _B2, _B3, _NO_THINKING_C1], "c1", 4)],
)
async def test_a_first_reply_without_thinking_voids_the_run_instead_of_passing_it_vacuously(
    smoke, prices, scripted, label, sent
):
    run = await _run(smoke, prices, scripted)

    first = run.probe.steps[-1]
    assert (first.label, first.thinking_blocks) == (label, 0)  # precondition: that reply really held no thinking
    assert first.writes > 0 and first.reads == 0  # and its start was cold, so only the thinking is missing
    assert len(run.paid) == sent
    assert run.probe.verdict == "INVALID" and label in run.probe.invalid and "thinking" in run.probe.invalid


_CUT_B2 = ([_THOUGHT, text("cut off")], "max_tokens", _usage(w5=200, read=1000, out=8000, uncached=10))
_CUT_C2 = ([_THOUGHT, text("cut off")], "max_tokens", _usage(w1=750, w5=150, out=8000, uncached=8), _DROPPED)


@pytest.mark.parametrize(
    ("scripted", "label", "sent"),
    [([_B1, _CUT_B2], "b2", 2), ([_B1, _B2, _B3, _C1, _CUT_C2], "c2", 5)],
)
async def test_a_truncated_reply_voids_the_run_whatever_else_it_shows(smoke, prices, scripted, label, sent):
    run = await _run(smoke, prices, scripted)

    assert len(run.probe.steps) == sent  # precondition: the run got as far as the truncated request
    assert len(run.paid) == sent
    assert run.probe.steps[-1].record.stop_reason == "max_tokens"
    assert run.probe.verdict == "INVALID"
    assert label in run.probe.invalid and "max_tokens" in run.probe.invalid


_QUIET_C2 = ([_THOUGHT, text("Kyiv is cold.")], "end_turn", _usage(w5=100, read=800, out=70, uncached=8))


async def test_a_control_that_costs_nothing_voids_the_run_because_the_probe_could_not_have_failed(smoke, prices):
    run = await _run(smoke, prices, [_B1, _B2, _B3, _C1, _QUIET_C2])

    c1, c2 = run.probe.step("c1"), run.probe.step("c2")
    assert c2.reads >= c1.prompt_tokens - smoke.PROBE_READ_SLACK and c2.record.thinking_dropped == 0  # precondition
    assert _check(run.probe.checks, "control").passed is False
    assert run.probe.verdict == "INVALID" and "could not have failed" in run.probe.invalid


async def test_a_registry_with_nothing_to_defer_is_refused_before_anything_is_sent(smoke, prices):
    every_tool_is_core = tuple(t["name"] for t in _SCHEMAS)

    run = await _run(smoke, prices, [], core=every_tool_is_core)

    assert run.probe.verdict == "INVALID" and "nothing to defer" in run.probe.invalid
    assert run.counting.bodies == [] and run.paid == []  # not even a free count


@pytest.mark.parametrize(
    ("core", "added", "needle"),
    [
        (_CORE + (_WEATHER,), _WEATHER, "core"),  # a core tool is never deferred, so it is never added
        (_CORE, "never_registered", "not registered"),
    ],
)
async def test_the_added_tool_has_to_be_a_deferred_tool_of_the_registry(smoke, prices, core, added, needle):
    settings = _settings()
    async with ScriptedAnthropic(settings, []) as llm:
        probe = await smoke.run_probe(
            llm.provider, _SCHEMAS, _SYSTEM, core, added,
            gate=smoke.RequestGate(20, 5.0), nonce=_NONCE, control_nonce=_CONTROL_NONCE, reorder_nonce=_REORDER_NONCE,
            prices=prices,
            emit=lambda _line: None,
        )  # fmt: skip

    assert probe.verdict == "INVALID" and needle in probe.invalid
    assert llm.requests == []  # nothing was sent


def _marker(nonce: str) -> str:
    return f" [run {nonce}]"


async def test_the_nonce_marks_the_first_core_tool_and_the_two_arms_share_it(smoke, prices):
    run = await _run(smoke, prices)

    assert len(run.paid) == 7 and len(run.counting.bodies) == 9  # precondition: every body is checked
    registry = {t["name"]: t for t in _SCHEMAS}
    first_core = next(t["name"] for t in _SCHEMAS if t["name"] in _CORE)  # tools[0] is not core in this registry
    assert _SCHEMAS[0]["name"] not in _CORE

    def description(body: dict[str, Any], name: str) -> str:
        return _by_name(body["tools"])[name]["description"]

    shared = [*run.counting.bodies[:3], *run.paid[:3]]  # counts a, b, core-only and B1-B3
    for body in shared:
        assert description(body, first_core) == registry[first_core]["description"] + _marker(_NONCE)
    for body in [*run.paid[3:5]]:  # the control has its own marker, of the same length
        assert description(body, first_core) == registry[first_core]["description"] + _marker(_CONTROL_NONCE)
    assert len(_NONCE) == len(_CONTROL_NONCE)
    # nothing but that one description differs from the registry (defer flags and the breakpoint aside)
    for body in [*shared, *run.paid[3:5]]:
        for tool in body["tools"]:
            plain = {k: v for k, v in tool.items() if k not in ("defer_loading", "cache_control")}
            expected = dict(registry[tool["name"]])
            if tool["name"] == first_core:
                expected["description"] += _marker(_NONCE if body in shared else _CONTROL_NONCE)
            assert plain == expected


@pytest.mark.parametrize(
    ("nonce", "control", "reorder"),
    [
        ("a" * 16, "a" * 16, "c" * 16),  # B and the control share a cache key
        ("a" * 16, "b" * 16, "a" * 16),  # B and the deferred-breakpoint arm do
        ("a" * 16, "b" * 16, "b" * 16),  # the control and the arm do
        ("a" * 16, "b" * 12, "c" * 16),  # not the same tokens
        ("a" * 16, "b" * 16, "c" * 20),
    ],
)
async def test_three_nonces_that_are_equal_or_of_different_length_are_refused(smoke, prices, nonce, control, reorder):
    async with ScriptedAnthropic(_settings(), []) as llm:
        probe = await smoke.run_probe(
            llm.provider, _SCHEMAS, _SYSTEM, _CORE, _WEATHER,
            gate=smoke.RequestGate(20, 5.0), nonce=nonce, control_nonce=control, reorder_nonce=reorder,
            prices=prices, emit=lambda _line: None,
        )  # fmt: skip

    assert probe.verdict == "INVALID" and "nonce" in probe.invalid
    assert llm.requests == []


_ANSWERED_B2 = ([_THOUGHT, text("It is cold in Kyiv.")], "end_turn", _usage(w5=200, read=1000, out=60, uncached=10))


async def test_a_second_turn_that_calls_no_tool_skips_turn_three_and_still_runs_the_control(smoke, prices):
    run = await _run(smoke, prices, [_B1, _ANSWERED_B2, _C1, _C2, _D1, _D2])

    assert [s.label for s in run.probe.steps] == ["b1", "b2", "c1", "c2", "d1", "d2"]
    assert len(run.paid) == 6  # precondition: the control and the deferred-breakpoint arm ran after the skipped turn
    assert _check(run.probe.checks, "tool").passed is False
    assert _check(run.probe.checks, "turn three").passed is None
    assert run.probe.verdict == "FAIL"


_BILLED_B1 = ([_THOUGHT, text("A, B, C.")], "end_turn", _usage(w1=5_000, w5=100, out=80, uncached=5))


async def test_the_run_stops_after_b1_when_deferral_saved_nothing(smoke, prices):
    run = await _run(smoke, prices, [_BILLED_B1])

    a = next(c.tokens for c in run.probe.counts if c.label == "a")
    assert run.probe.step("b1").prompt_tokens >= smoke.PROBE_NO_SAVING_SHARE * a  # precondition: B1 cost as much
    assert len(run.paid) == 1  # nothing was sent after B1: the rest could not change the answer
    assert "saved" in run.probe.aborted and run.probe.verdict == "FAIL" and run.probe.exit_code == 3
    assert _check(run.probe.checks, "billing").passed is False


_BETA_REJECTED = (
    "Unexpected value(s) `thinking-binding-controls-2026-08-01` for the `anthropic-beta` header. "
    "Please consult our documentation at docs.claude.com"
)


async def test_a_rejected_request_is_recorded_verbatim_and_never_retried_or_learned_from(smoke, prices):
    from anthropic_sse import Reject

    from pincer.llm.capabilities import SWITCHES

    run = await _run(smoke, prices, [Reject(400, _BETA_REJECTED)])

    assert len(run.paid) == 1  # exactly one request: no retry, no second attempt without the beta
    assert run.probe.rejected == f"b1: HTTP 400: {_BETA_REJECTED}"
    assert run.probe.verdict == "REJECTED" and run.probe.exit_code == 1
    assert SWITCHES.listed() == []  # the endpoint's capabilities were not touched: the probe saw the error itself
    assert len(run.probe.counts) == 9  # what was measured before the rejection is kept


async def test_a_rejection_on_a_later_request_keeps_what_the_earlier_ones_measured(smoke, prices):
    from anthropic_sse import Reject

    run = await _run(smoke, prices, [_B1, Reject(400, "messages.3: role 'system' is not supported on this model")])

    assert [s.label for s in run.probe.steps] == ["b1"]
    assert run.probe.rejected.startswith("b2: HTTP 400: messages.3: role 'system' is not supported")
    assert len(run.paid) == 2


async def test_a_failure_that_is_not_a_rejection_stops_the_run_and_is_never_retried(smoke, prices):
    run = await _run(smoke, prices, [_B1, 429])

    assert len(run.paid) == 2  # the SDK did not send the rate-limited request again
    assert run.probe.error and "b2" in run.probe.error and run.probe.verdict == "ERROR"
    assert [s.label for s in run.probe.steps] == ["b1"]


async def test_the_request_limit_stops_the_run_before_the_request_over_it(smoke, prices):
    run = await _run(smoke, prices, gate=smoke.RequestGate(11, 5.0))  # 9 counts, then room for 2 paid requests

    assert [s.label for s in run.probe.steps] == ["b1", "b2"]
    assert len(run.paid) == 2  # the third was refused before sending
    assert "request limit of 11" in run.probe.refused and run.probe.verdict == "INCOMPLETE"


async def test_the_spend_cap_stops_the_run_before_the_request_that_would_pass_it(smoke, prices):
    run = await _run(smoke, prices, gate=smoke.RequestGate(20, 0.001))  # B1 alone costs $0.0049

    assert [s.label for s in run.probe.steps] == ["b1"]
    assert len(run.paid) == 1
    assert "spend cap" in run.probe.refused and run.probe.verdict == "INCOMPLETE"


# ── the free phase: block shapes, and the gate that keeps a refused shape from costing money ──

_NO_SYSTEM_ROLE = "messages: role 'system' is not supported by token counting"


def _refuse_additions_under(beta: str):
    """A fake counter that refuses any body with a system message sent under `beta`."""

    def refuse(body: dict[str, Any], header: str) -> str | None:
        has_system = any(m["role"] == "system" for m in body["messages"])
        return _NO_SYSTEM_ROLE if has_system and beta in header else None

    return refuse


async def test_the_free_phase_counts_and_checks_the_shapes_without_sending_a_paid_request(smoke, prices):
    gate = smoke.RequestGate(20, 5.0)

    run = await _run(smoke, prices, [], counts_only=True, gate=gate)

    assert run.paid == [] and run.probe.steps == []
    assert gate.sent == 9 and len(run.probe.counts) == 9  # precondition: all nine counts were taken
    shapes = {c.name: c for c in run.probe.shape_checks}
    assert (shapes["inline header"].passed, shapes["older header"].passed) == (True, True)
    assert shapes["undeclared refused"].passed is True and shapes["no beta"].passed is True
    assert run.probe.checks == run.probe.shape_checks  # the free phase's verdict is its shape checks
    assert run.probe.verdict == "PASS" and run.probe.exit_code == 0


async def test_an_addition_the_counter_accepts_for_an_undeclared_tool_voids_the_free_check(smoke, prices):
    run = await _run(smoke, prices, [], counts_only=True, lenient=True)

    assert _check(run.probe.shape_checks, "undeclared refused").passed is False  # it was accepted: it cannot fail
    assert run.probe.verdict == "INVALID" and "cannot fail" in run.probe.invalid


async def test_a_refused_inline_shape_is_recorded_verbatim_and_stops_a_paid_run_before_it_sends(smoke, prices):
    run = await _run(smoke, prices, _PAID, refuse=_refuse_additions_under(smoke.PROBE_BETA))

    assert run.paid == []  # nothing was paid for a shape the free counter had already refused
    counted = _count(run, "b-turn2-addition")
    assert counted.tokens is None and counted.error == f"HTTP 400: {_NO_SYSTEM_ROLE}"
    assert run.probe.rejected == f"count b-turn2-addition: HTTP 400: {_NO_SYSTEM_ROLE}"
    assert run.probe.verdict == "REJECTED" and run.probe.exit_code == 1


async def test_the_shape_gate_can_be_lifted_so_the_paid_shape_is_tried_on_its_own(smoke, prices):
    run = await _run(smoke, prices, _PAID, refuse=_refuse_additions_under(smoke.PROBE_BETA), shape_gate=False)

    assert len(run.paid) == 7  # the paid requests went out although the free count of the addition was refused
    assert run.probe.rejected == "" and run.probe.verdict == "PASS"
    assert _count(run, "b-turn2-addition").error == f"HTTP 400: {_NO_SYSTEM_ROLE}"  # still on record


async def test_a_refused_older_header_is_a_finding_not_a_stop(smoke, prices):
    run = await _run(smoke, prices, [], counts_only=True, refuse=_refuse_additions_under(smoke.PROBE_BETA_OLD))

    shapes = {c.name: c for c in run.probe.shape_checks}
    assert shapes["inline header"].passed is True  # precondition: the header the probe sends was accepted
    assert shapes["older header"].passed is False and shapes["older header"].decisive is False
    assert _NO_SYSTEM_ROLE in shapes["older header"].detail
    assert run.probe.verdict == "PASS"


# ── the command line: the dry run, the ceiling, the live wiring ──


def _never_build_core(*args: Any) -> Any:
    raise AssertionError("a real core was built")


def _never_build_provider(*args: Any) -> Any:
    raise AssertionError("a provider was built")


def _planned(out: str) -> list[str]:
    return [line.split(" check=")[1].split(" ")[0] for line in out.splitlines() if "check=deferred-probe" in line]


def test_dry_run_lists_every_probe_request_and_sends_nothing(smoke, capsys, monkeypatch):
    monkeypatch.setattr(httpx.AsyncClient, "send", _no_network)
    monkeypatch.setattr(httpx.Client, "send", _no_network)

    code = smoke.main(
        ["--deferred-probe", "--dry-run"], settings=_settings(), build=_never_build_provider,
        build_core=_never_build_core,
    )  # fmt: skip

    out = capsys.readouterr().out
    assert code == 0
    assert _planned(out) == [
        *(
            f"deferred-probe/{label}" for label in ("b1", "b2", "b3", "c1", "c2", "d1", "d2")
        ),  # paid, in the order they are sent
        *(f"deferred-probe/count-{label}" for label in smoke.PROBE_COUNT_LABELS),
    ]
    lines = [line for line in out.splitlines() if "check=deferred-probe" in line]
    paid = [line for line in lines if "kind=" not in line]
    assert len(paid) == 7 and all(line.startswith("anthropic:claude-sonnet-5-5 ") for line in paid)
    assert all("max_tokens=8000" in line for line in paid)
    assert sum("kind=count_tokens" in line for line in lines) == 9
    assert "16 requests (9 free token counts" in out and "$0.40" in out and "18 requests" in out
    assert "nothing was sent" in out


def test_a_dry_run_of_the_free_phase_lists_only_the_counts(smoke, capsys):
    code = smoke.main(
        ["--deferred-probe", "--count-only", "--dry-run"], settings=_settings(), build=_never_build_provider,
        build_core=_never_build_core,
    )  # fmt: skip

    out = capsys.readouterr().out
    assert code == 0
    assert _planned(out) == [f"deferred-probe/count-{label}" for label in smoke.PROBE_COUNT_LABELS]
    assert "9 requests (9 free token counts" in out and "11 requests" in out and "nothing was sent" in out


def test_a_probe_plan_over_the_request_ceiling_is_refused_before_anything_is_built(
    smoke, capsys, monkeypatch, tmp_path
):
    monkeypatch.setattr(smoke, "MAX_LIVE_REQUESTS", 15)  # the plan is 16

    code = smoke.main(
        ["--deferred-probe", "--out-dir", str(tmp_path)], settings=_settings(), build=_never_build_provider,
        build_core=_never_build_core,
    )  # fmt: skip

    captured = capsys.readouterr()
    assert code == 2
    assert "Refusing to run: 16 requests" in captured.err and captured.out == ""


def test_a_dry_run_over_the_request_ceiling_says_it_would_be_refused(smoke, capsys, monkeypatch):
    monkeypatch.setattr(smoke, "MAX_LIVE_REQUESTS", 15)

    code = smoke.main(
        ["--deferred-probe", "--dry-run"], settings=_settings(), build=_never_build_provider,
        build_core=_never_build_core,
    )  # fmt: skip

    assert code == 2 and "16 requests" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        ["--count-only"],  # a modifier of the probe, on its own
        ["--no-shape-gate"],
        ["--deferred-probe", "--cost-baseline", "--dry-run"],  # two different measurements in one run
        ["--deferred-probe", "--census"],
        ["--deferred-probe"],  # a live run with no scratch directory
        ["--deferred-probe", "--out-dir", "relative/scratch"],
    ],
)
def test_the_probe_flags_are_refused_in_combinations_that_make_no_sense(smoke, capsys, argv):
    with pytest.raises(SystemExit) as raised:
        smoke.main(argv, settings=_settings(), build=_never_build_provider, build_core=_never_build_core)

    assert raised.value.code == 2
    assert capsys.readouterr().err  # it said why


class ProbeCoreBuilder:
    """`build_core=` for the probe: a registry of schemas and a system prompt, recording how it was asked for."""

    def __init__(self, smoke, schemas=_SCHEMAS) -> None:
        self.smoke, self.schemas = smoke, schemas
        self.asked: list[tuple[Any, Path]] = []
        self.closed = 0

    async def __call__(self, settings: Settings, out_dir: Path) -> Any:
        from types import SimpleNamespace

        self.asked.append((settings, out_dir))

        async def build_prompt(user_id: str, **kwargs: Any) -> str:
            return _SYSTEM

        async def close() -> None:
            self.closed += 1

        agent = SimpleNamespace(tool_selector=None, _build_system_prompt=build_prompt)
        tools = SimpleNamespace(get_schemas=lambda: self.schemas)
        return self.smoke.BaselineCore(agent=agent, tools=tools, mcp_manager=None, close=close)


class ProviderBuilder:
    """`build=` for the script: the scripted API with the fake token counter, built on first use."""

    def __init__(self, scripted, refuse=None, settings=None) -> None:
        self.scripted, self.refuse, self.settings = scripted, refuse, settings or _settings()
        self.llm: ScriptedAnthropic | None = None
        self.counting: ProbeTransport | None = None
        self.asked: list[tuple[str, str]] = []

    def __call__(self, settings: Settings, provider: str, model: str) -> Any:
        self.asked.append((provider, model))
        self.llm = ScriptedAnthropic(self.settings, list(self.scripted))
        self.counting = ProbeTransport(self.llm, self.refuse)
        serve_anthropic(self.llm.provider, self.counting)
        return self.llm.provider


def _live_probe(smoke, monkeypatch, prices, scripted, *, refuse=None, schemas=_SCHEMAS):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    monkeypatch.setattr(
        smoke, "source_state", lambda repo: {"head": "abc1234", "base": "def5678", "src_identical": True}
    )

    async def census(tools, mcp, selector):
        return smoke.RegistryCensus(
            tool_count=len(schemas), servers={}, disabled=(), always_included=_CORE, selection_applies=False
        )

    monkeypatch.setattr(smoke, "registry_census", census)
    return ProbeCoreBuilder(smoke, schemas), ProviderBuilder(scripted, refuse)


def _probe_main(smoke, tmp_path, cores, providers, *flags):
    return smoke.main(
        ["--deferred-probe", "--out-dir", str(tmp_path), *flags], settings=_settings(), build=providers,
        build_core=cores,
    )  # fmt: skip


def test_a_live_probe_prints_the_counts_every_request_the_checks_and_the_verdict(
    smoke, capsys, monkeypatch, tmp_path, prices
):
    cores, providers = _live_probe(smoke, monkeypatch, prices, _PAID)

    code = _probe_main(smoke, tmp_path, cores, providers)

    out = capsys.readouterr().out
    assert code == 0, out
    assert cores.closed == 1 and cores.asked[0][1] == tmp_path  # the registry was read once, then shut down
    assert providers.asked == [("anthropic", "claude-sonnet-5-5")]
    assert len(providers.llm.requests) == 7 and len(providers.counting.bodies) == 9
    assert os.environ["PINCER_DATABASE_URL"] == f"sqlite:///{tmp_path / 'baseline.db'}"  # the scratch database
    for label in smoke.PROBE_COUNT_LABELS:
        assert f"count {label}: " in out
    for label in smoke.PROBE_PAID_LABELS:
        assert f"{label}: prompt=" in out
    assert "PASS  billing" in out and "PASS  reads" in out and "PASS  control" in out
    assert "verdict: PASS" in out
    assert "cache_control on" in out and "deferred" in out  # where the breakpoint sat, and whether that tool was
    assert "nonce=" in out and "control nonce=" in out


def test_the_probe_names_the_added_tool_by_its_prefix_and_never_touches_a_core_one(
    smoke, capsys, monkeypatch, tmp_path, prices
):
    cores, providers = _live_probe(smoke, monkeypatch, prices, _PAID)

    code = _probe_main(smoke, tmp_path, cores, providers)

    assert code == 0, capsys.readouterr().out
    assert providers.llm.requests[1]["messages"][-1] == smoke.tool_addition([_WEATHER])  # the real registry's tool


def test_a_registry_without_a_deferred_weather_tool_stops_before_any_request(
    smoke, capsys, monkeypatch, tmp_path, prices
):
    schemas = [t for t in _SCHEMAS if not t["name"].startswith("openweathermap__")]
    cores, providers = _live_probe(smoke, monkeypatch, prices, _PAID, schemas=schemas)

    code = _probe_main(smoke, tmp_path, cores, providers)

    out = capsys.readouterr().out
    assert code == 1 and "openweathermap__" in out and "FAIL" in out
    assert providers.llm is None or providers.llm.requests == []
    assert cores.closed == 1  # what was started is shut down


def test_the_free_phase_sends_nothing_paid_and_says_which_shapes_the_api_took(
    smoke, capsys, monkeypatch, tmp_path, prices
):
    cores, providers = _live_probe(smoke, monkeypatch, prices, [])

    code = _probe_main(smoke, tmp_path, cores, providers, "--count-only")

    out = capsys.readouterr().out
    assert code == 0, out
    assert providers.llm.requests == [] and len(providers.counting.bodies) == 9
    assert "PASS  inline header" in out and "PASS  older header" in out and "PASS  undeclared refused" in out
    assert "verdict: PASS" in out
    document = json.loads(next(tmp_path.glob("probe-*.json")).read_text())
    assert document["meta"]["count_only"] is True and document["steps"] == []


def test_a_refused_shape_in_the_free_phase_is_printed_verbatim_and_exits_one(
    smoke, capsys, monkeypatch, tmp_path, prices
):
    cores, providers = _live_probe(smoke, monkeypatch, prices, [], refuse=_refuse_additions_under(smoke.PROBE_BETA))

    code = _probe_main(smoke, tmp_path, cores, providers, "--count-only")

    out = capsys.readouterr().out
    assert code == 1
    assert f"count b-turn2-addition: REFUSED  HTTP 400: {_NO_SYSTEM_ROLE}" in out
    assert "verdict: REJECTED" in out
    assert json.loads(next(tmp_path.glob("probe-*.json")).read_text())["rejected"].endswith(_NO_SYSTEM_ROLE)


def test_a_failed_probe_exits_three_and_says_which_check_failed(smoke, capsys, monkeypatch, tmp_path, prices):
    cores, providers = _live_probe(smoke, monkeypatch, prices, [_B1, _ANSWERED_B2, _C1, _C2, _D1, _D2])

    code = _probe_main(smoke, tmp_path, cores, providers)

    out = capsys.readouterr().out
    assert code == 3
    assert "FAIL  tool" in out and "verdict: FAIL" in out


def test_a_void_probe_exits_one_says_why_and_is_still_saved(smoke, capsys, monkeypatch, tmp_path, prices):
    cores, providers = _live_probe(smoke, monkeypatch, prices, [_WARM_B1])

    code = _probe_main(smoke, tmp_path, cores, providers)

    out = capsys.readouterr().out
    assert code == 1
    assert "INVALID: b1 was not a cold start" in out and "verdict: INVALID" in out
    assert json.loads(next(tmp_path.glob("probe-*.json")).read_text())["invalid"].startswith("b1 was not a cold")


def test_an_error_text_never_prints_a_key(smoke, capsys, monkeypatch, tmp_path, prices):
    from anthropic_sse import Reject

    cores, providers = _live_probe(smoke, monkeypatch, prices, [Reject(401, "invalid x-api-key sk-ant-test given")])

    code = _probe_main(smoke, tmp_path, cores, providers)

    out = capsys.readouterr().out
    assert code == 1
    assert "sk-ant-test" not in out and "<redacted>" in out and "REJECTED" in out


def test_the_probe_only_runs_on_anthropic_direct_with_the_baseline_model(smoke, capsys, tmp_path):
    settings = _settings(default_provider="openai", openai_api_key="sk-openai-test-key")

    code = smoke.main(
        ["--deferred-probe", "--out-dir", str(tmp_path)], settings=settings, build=_never_build_provider,
        build_core=_never_build_core,
    )  # fmt: skip

    assert code == 1 and "FAIL  probe target" in capsys.readouterr().out


def test_a_live_probe_is_refused_when_its_database_is_not_the_scratch_one(smoke, capsys, monkeypatch, tmp_path):
    secret_url = "postgresql://owner:hunter2secret@db.example.invalid:5432/pincer"
    monkeypatch.setenv("PINCER_DATABASE_URL", secret_url)
    monkeypatch.setattr(smoke, "isolate_environment", lambda out_dir: None)  # isolation did not take effect

    code = smoke.main(
        ["--deferred-probe", "--out-dir", str(tmp_path)], settings=_settings(), build=_never_build_provider,
        build_core=_never_build_core,
    )  # fmt: skip

    out = capsys.readouterr().out
    assert code == 1 and "FAIL  database" in out
    assert "hunter2secret" not in out and "db.example.invalid" not in out


def test_the_saved_json_keeps_the_raw_usage_the_drops_the_layout_and_the_block_shapes(
    smoke, capsys, monkeypatch, tmp_path, prices
):
    cores, providers = _live_probe(smoke, monkeypatch, prices, _PAID)

    code = _probe_main(smoke, tmp_path, cores, providers)

    out = capsys.readouterr().out
    assert code == 0, out
    (path,) = tmp_path.glob("probe-*.json")
    assert f"saved: {path}" in out
    document = json.loads(path.read_text())
    assert [s["label"] for s in document["steps"]] == ["b1", "b2", "b3", "c1", "c2", "d1", "d2"]
    b1 = document["steps"][0]
    assert b1["record"]["raw_usage"]["cache_creation"]["ephemeral_1h_input_tokens"] == 900  # as the API said it
    assert document["steps"][4]["transformations"] == _DROPPED["input_transformations"]  # the drop, raw
    assert document["verdict"] == "PASS" and document["meta"]["nonce"] in out
    assert document["layout"] == {
        "cache_control_on": _WEATHER,
        "cache_control_index": 5,
        "tools_declared": 6,
        "tools_deferred": 3,
        "on_a_deferred_tool": True,
    }
    shapes = document["shapes"]
    assert shapes["tool_addition_message"] == smoke.tool_addition([_WEATHER])
    assert shapes["deferred_tool"]["defer_loading"] is True and "description" in shapes["deferred_tool"]
    assert shapes["tool_with_breakpoint"]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert shapes["thinking"] == {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    assert smoke.PROBE_BETA in shapes["betas"] and smoke.BINDING_BETA in shapes["betas"]
    assert document["headers"] == {
        "sent": b1["betas"],
        "inline_accepted_by_free_count": True,
        "older_accepted_by_free_count": True,
    }
    assert [c["label"] for c in document["counts"]] == list(smoke.PROBE_COUNT_LABELS)


def test_the_saved_json_holds_neither_the_prompt_nor_a_key_nor_a_tool_description(
    smoke, capsys, monkeypatch, tmp_path, prices
):
    from anthropic_sse import Reject

    cores, providers = _live_probe(smoke, monkeypatch, prices, [_B1, Reject(401, "bad key sk-ant-test given")])

    code = _probe_main(smoke, tmp_path, cores, providers)

    assert code == 1, capsys.readouterr().out
    raw = next(tmp_path.glob("probe-*.json")).read_text()
    assert json.loads(raw)["rejected"].startswith("b2: HTTP 401")  # precondition: the error text is in the file
    assert "sk-ant-test" not in raw and "<redacted>" in raw
    assert _SYSTEM[:60] not in raw  # the system prompt is never saved
    assert all(t["description"] not in raw for t in _SCHEMAS)  # nor any tool's text, only its size


def test_the_private_methods_the_probe_leans_on_keep_their_signatures():
    """The probe builds Pincer's own request and sends it itself, so it calls four private methods. A rename or a
    reordered parameter must break here, loudly, and not make the probe send something else than Pincer does."""
    import inspect

    from pincer.core.agent import Agent
    from pincer.llm.anthropic_common import AnthropicCompatibleProvider

    build = inspect.signature(AnthropicCompatibleProvider._build_kwargs).parameters
    assert list(build)[:7] == ["self", "messages", "tools", "model", "max_tokens", "temperature", "system"]
    assert list(inspect.signature(AnthropicCompatibleProvider._call_with_retry).parameters) == ["self", "kwargs"]
    assert list(inspect.signature(AnthropicCompatibleProvider._parse_response).parameters) == ["self", "response"]
    prompt = inspect.signature(Agent._build_system_prompt).parameters
    assert list(prompt)[:2] == ["self", "user_id"]
    assert prompt["tool_names"].kind is inspect.Parameter.KEYWORD_ONLY and prompt["tool_names"].default is None


async def test_the_probe_sends_each_reply_back_the_way_pincer_stores_and_replays_it(smoke, prices):
    run = await _run(smoke, prices)

    assert len(run.paid) == 7  # precondition
    thought = {"type": "thinking", "thinking": "Weigh the three stops.", "signature": "SIG-1"}
    assert run.paid[1]["messages"][1] == {
        "role": "assistant",
        "content": [thought, {"type": "text", "text": "A, B, C."}],
    }
    assert run.paid[2]["messages"][4] == {
        "role": "assistant",
        "content": [thought, {"type": "tool_use", "id": "tu_1", "name": _WEATHER, "input": {"city": "Kyiv"}}],
    }
    result = run.paid[2]["messages"][5]["content"][0]
    assert (result["tool_use_id"], result["content"]) == ("tu_1", smoke.PROBE_CANNED_RESULT)


# ── the deferred-breakpoint arm: the same tools with a deferred one moved last, so the breakpoint sits on it ──


async def test_the_arm_declares_the_same_tools_with_a_deferred_one_last_and_asks_a_new_question(smoke, prices):
    run = await _run(smoke, prices)

    b1, d1, d2 = run.paid[0], run.paid[5], run.paid[6]
    assert len(run.paid) == 7  # precondition: both requests of the arm were sent
    assert sorted(t["name"] for t in d1["tools"]) == sorted(t["name"] for t in b1["tools"])  # the same tools
    # (this registry already ends on a deferred tool, so nothing moves; the real case, a core tool last, is below)
    assert d1["tools"][-1]["name"] == _WEATHER and d1["tools"][-1]["defer_loading"] is True
    assert [t["name"] for t in d1["tools"] if "cache_control" in t] == [_WEATHER]  # the breakpoint is on it
    assert d1["tools"] == d2["tools"]  # turn two of the arm declares exactly what turn one did
    assert [m["role"] for m in d2["messages"]] == ["user", "assistant", "user"]  # no addition: nothing is surfaced
    assert d2["messages"][2]["content"] == smoke.PROBE_TURN3 and d2["messages"][0] == d1["messages"][0]


_CORE_LAST = [
    _schema(n) for n in ("websearch__search", "file_read", "slack__post", _WEATHER, "memory__recall", "make_call")
]


async def test_a_core_tool_last_in_the_registry_is_the_case_the_arm_exists_for(smoke, prices):
    run = await _run(smoke, prices, schemas=_CORE_LAST)

    b1, d1 = run.paid[0], run.paid[5]
    assert len(run.paid) == 7 and b1["tools"][-1]["name"] == "make_call"  # precondition: B ends on a core tool
    assert [t["name"] for t in b1["tools"] if "cache_control" in t] == ["make_call"]
    assert d1["tools"][-1]["name"] == _WEATHER and d1["tools"][-1].get("defer_loading") is True  # moved last
    assert [t["name"] for t in d1["tools"] if "cache_control" in t] == [_WEATHER]
    others = [t["name"] for t in d1["tools"][:-1]]
    assert others == [t["name"] for t in _CORE_LAST if t["name"] != _WEATHER]  # the rest keep their order
    assert run.probe.step("b1").cache_control_deferred is False and run.probe.step("d1").cache_control_deferred is True
    reordered = _count_body(run, "b-reordered")["tools"]  # the free count asks about the same reordering
    assert reordered[-1]["name"] == _WEATHER and [t["name"] for t in reordered] == [t["name"] for t in d1["tools"]]


async def test_the_arm_has_its_own_nonce_and_the_reordered_count_shares_bs(smoke, prices):
    run = await _run(smoke, prices)

    first_core = next(t["name"] for t in _SCHEMAS if t["name"] in _CORE)
    registry = {t["name"]: t for t in _SCHEMAS}

    def description(body: dict[str, Any]) -> str:
        return _by_name(body["tools"])[first_core]["description"]

    assert len(run.paid) == 7 and len(run.counting.bodies) == 9  # precondition
    for body in run.paid[5:]:
        assert description(body) == registry[first_core]["description"] + _marker(_REORDER_NONCE)
    # the count that shows reordering is free of token cost is compared with B's own count: same marker
    reordered = _count_body(run, "b-reordered")
    assert description(reordered) == registry[first_core]["description"] + _marker(_NONCE)
    assert description(_count_body(run, "b")) == description(reordered)
    assert smoke.PROBE_BETA in run.counting.betas[run.probe.counts.index(_count(run, "b-reordered"))]
    assert len({_NONCE, _CONTROL_NONCE, _REORDER_NONCE}) == 3


_WARM_D1 = ([_THOUGHT, text("A, B, C.")], "end_turn", _usage(w1=100, read=900, out=80, uncached=5))
_D1_WITHOUT_THINKING = ([text("A, B, C.")], "end_turn", _usage(w1=900, w5=100, out=80, uncached=5))


async def test_a_warm_start_of_the_arm_voids_the_run(smoke, prices):
    run = await _run(smoke, prices, [_B1, _B2, _B3, _C1, _C2, _WARM_D1])

    assert len(run.paid) == 6 and run.probe.steps[-1].label == "d1"
    assert run.probe.verdict == "INVALID" and "d1" in run.probe.invalid and "cold" in run.probe.invalid


async def test_a_first_reply_of_the_arm_without_thinking_does_not_void_a_read_back_that_needs_none(smoke, prices):
    run = await _run(smoke, prices, [_B1, _B2, _B3, _C1, _C2, _D1_WITHOUT_THINKING, _D2])

    assert run.probe.step("d1").thinking_blocks == 0  # precondition: no thinking in D1
    assert len(run.paid) == 7 and run.probe.invalid == ""  # whether a prefix is read does not depend on it
    assert _check(run.probe.checks, "layout").passed is True


@pytest.mark.parametrize(
    ("scripted", "sent", "stopped"),
    [
        ([_BILLED_B1], 1, "aborted"),  # deferral saved nothing
        ([_WARM_B1], 1, "invalid"),
        (
            [_B1, _B2, _B3, _C1, _QUIET_C2],
            5,
            "invalid",
        ),  # the control could not have failed: nothing worth a deferred arm
        ([_B1, _B2, _B3, _C1, _CUT_C2], 5, "invalid"),
        ([_B1, _B2, _B3, _C1, 429], 5, "error"),  # C2 was sent and failed; the arm after it was not
    ],
)
async def test_the_arm_is_not_sent_once_the_run_has_stopped(smoke, prices, scripted, sent, stopped):
    run = await _run(smoke, prices, scripted)

    assert len(run.paid) == sent  # nothing expensive followed what stopped the run
    assert not any(s.label.startswith("d") for s in run.probe.steps)
    assert getattr(run.probe, stopped)


async def test_the_request_limit_can_stop_the_run_in_the_arm(smoke, prices):
    run = await _run(smoke, prices, gate=smoke.RequestGate(9 + 6, 5.0))  # 9 counts, then six paid requests

    assert [s.label for s in run.probe.steps] == ["b1", "b2", "b3", "c1", "c2", "d1"]
    assert "request limit of 15" in run.probe.refused and run.probe.verdict == "INCOMPLETE"
    assert _check(run.probe.checks, "layout").passed is None  # B2 read, but the arm's read-back never happened
