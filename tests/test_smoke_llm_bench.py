"""Tests for the one-topic weather benchmark of scripts/smoke_llm.py (`--cost-baseline --script weather`).

Five turns about the weather in one city run through the real agent on the deferred wire, with a worst-case admission
gate before every paid request. The agent, the selector and the provider are real; the API is scripted, so nothing
reaches the network.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from anthropic_sse import Reject, ScriptedAnthropic, text, tool_use
from pydantic import SecretStr
from test_smoke_llm_baseline import _usage
from test_smoke_llm_final import (
    REFERENCE,
    SONNET,
    WEATHER,
    Memory,
    SilentIndex,
    Transport,
    WordIndex,
    _cache_probe,
    _cli,
    _core,
    _cp_script,
    _no_network,
    _pair,
    _pair_script,
    _provider_builder,
    _selection_check,
)
from tool_index_fakes import Index

from pincer.config.pricing import PriceTable, load_price_table

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "smoke_llm.py"


@pytest.fixture(autouse=True)
def _guard_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _no_network)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _no_network)
    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", _no_network)
    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", _no_network)


@pytest.fixture(autouse=True)
def _restore_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PINCER_DATABASE_URL", "PINCER_MAX_TOKENS"):
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)


@pytest.fixture(scope="module")
def smoke() -> Any:
    spec = importlib.util.spec_from_file_location("smoke_llm_bench_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def prices(tmp_path: Path) -> PriceTable:
    config = tmp_path / "pricing"
    config.mkdir()
    (config / "pincer.toml").write_text((_SCRIPT.parents[1] / "pincer.toml").read_text())
    return load_price_table(config)


@pytest.fixture
def deferred_settings(settings):
    """Anthropic only, on Sonnet 5.5; seven tools at most, three kept free: a fresh list holds four. The registry has
    thirteen, so every conversation is above the cap and deferred."""
    return settings.model_copy(
        update={
            "anthropic_model": SONNET,
            "default_model": SONNET,
            "tool_selection_max": 7,
            "tool_selection_headroom": 3,
            "tool_selection_default": ["t0"],
            "memory_mcp_server": "memory",
            "reasoning_effort": "medium",
            "thinking": "adaptive",
            "prompt_cache_ttl": "1h",
        }
    )


@pytest.fixture
def reference(tmp_path: Path) -> Path:
    path = tmp_path / "reference" / "baseline.json"
    path.parent.mkdir()
    path.write_text(json.dumps(REFERENCE))
    return path


def _steps(*replies: Any) -> list[Any]:
    """A conversation whose every request reads the whole previous prompt, as a cache that works does: request 1
    writes 4,712 tokens (4,000 at 1h, 700 at 5m, 12 uncached); each later one reads the previous prompt and writes
    100 more."""
    scripted: list[Any] = []
    prompt = 0
    for number, (blocks, stop) in enumerate(replies):
        usage = (
            _usage(w5=700, w1=4000, out=40, uncached=12)
            if number == 0
            else _usage(w5=100, read=prompt, out=30, uncached=20)
        )
        prompt = usage["input_tokens"] + usage["cache_read_input_tokens"] + usage["cache_creation_input_tokens"]
        scripted.append((blocks, stop, usage))
    return scripted


def _weather_chain() -> list[Any]:
    """Turn 1 calls the weather tool (2 requests), turns 2, 3 and 5 answer in text, turn 4 calls the tool again."""
    return _steps(
        ([tool_use("tu_1", WEATHER, {"city": "Kyiv"})], "tool_use"),
        ([text("4C and light rain.")], "end_turn"),
        ([text("6C and cloudy tomorrow.")], "end_turn"),
        ([text("Yes, rain on Saturday.")], "end_turn"),
        ([tool_use("tu_2", WEATHER, {"city": "Lviv"})], "tool_use"),
        ([text("About the same.")], "end_turn"),
        ([text("Cold and wet all week.")], "end_turn"),
    )


async def _run(
    smoke, settings, scripted, session_manager, cost_tracker, prices, *, script=None, gate=None, nonce="n0nce", **kw
):
    async with ScriptedAnthropic(settings, scripted) as llm:
        core = await _core(smoke, settings, llm, session_manager, cost_tracker)
        baseline = await smoke.run_baseline(
            core,
            settings,
            gate=gate or smoke.RequestGate(60, 5.0),
            nonce=nonce,
            prices=prices,
            emit=lambda _line: None,
            script=script or smoke.SCRIPTS["weather"],
            **kw,
        )
    return baseline, llm


def _user_texts(request: dict[str, Any]) -> list[str]:
    """The text blocks of a request's user messages, in order."""
    return [
        block["text"]
        for message in request["messages"]
        if message["role"] == "user" and isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "text"
    ]


def _tool_results(request: dict[str, Any]) -> list[str]:
    return [
        block["content"] if isinstance(block["content"], str) else block["content"][0]["text"]
        for message in request["messages"]
        if isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "tool_result"
    ]


# ── 1. The tracer: the weather script through the real agent ─────────────────────────────────────────────────


async def test_the_weather_script_sends_its_five_turns_in_order_and_answers_the_tool_with_its_canned_result(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    baseline, llm = await _run(smoke, deferred_settings, _weather_chain(), session_manager, cost_tracker, prices)

    assert len(baseline.requests) == 7  # precondition: the whole conversation ran, the two tool turns in two requests
    prompts = [prompt for prompt, _ in smoke.WEATHER_TURNS]
    sent = [t for t in _user_texts(llm.requests[-1]) if t in prompts]
    assert sent == prompts
    assert _tool_results(llm.requests[1]) == [smoke.WEATHER_CANNED_RESULT]
    assert [r.turn for r in baseline.requests] == [1, 1, 2, 3, 4, 4, 5]


# ── 2. The free preflight: turn 1 must already be offered the weather tool ───────────────────────────────────


class ForecastIndex(WordIndex):
    """A tool index for the weather conversation: the weather tool for the first turn, t6 for the forecast and the
    umbrella questions (the same pick twice), nothing for the rest."""

    async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
        result = await Index.call_tool(self, name, args)
        if name == "tool_index_search":
            query = args["query"].lower()
            picks = [WEATHER] if "weather" in query else ["t6"] if "forecast" in query or "umbrella" in query else []
            result.structured_content["results"] = [{"name": n, "distance": 0.1} for n in picks]
        return result


class SilentMemory(Memory):
    """A memory server whose tool index ranks nothing for any query."""

    def __init__(self) -> None:
        super().__init__(SilentIndex())


async def test_a_weather_run_whose_first_turn_would_not_be_offered_the_weather_tool_is_refused_with_the_numbers(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    async with ScriptedAnthropic(deferred_settings, []) as llm:  # nothing is scripted: any request fails the test
        core = await _core(smoke, deferred_settings, llm, session_manager, cost_tracker, mcp=SilentMemory())
        with pytest.raises(smoke.BaselineRefused) as refused:
            await smoke.run_baseline(
                core,
                deferred_settings,
                gate=smoke.RequestGate(60, 5.0),
                nonce="n0nce",
                prices=prices,
                emit=lambda _line: None,
                warmup_s=0.2,
                script=smoke.SCRIPTS["weather"],
            )

    message = str(refused.value)
    assert "4 tools" in message  # the fresh list of turn 1 (seven at most, three kept free)
    assert "no tool starting 'openweathermap__' is in it" in message and "turn 3" not in message
    assert llm.requests == [] and llm.counts == []  # not one request, paid or counted


# ── 3. The record names the tools each addition surfaced ─────────────────────────────────────────────────────


def _addition_names_sent(request: dict[str, Any]) -> tuple[tuple[str, ...], ...]:
    """The tool names of each addition message of a request body, read from the wire."""
    return tuple(
        tuple(block["tool"]["name"] for block in message["content"] if block["type"] == "tool_addition")
        for message in request["messages"]
        if message["role"] == "system"
    )


async def test_a_request_record_names_the_tools_each_addition_message_surfaced(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    baseline, llm = await _run(smoke, deferred_settings, _weather_chain(), session_manager, cost_tracker, prices)

    sent = [_addition_names_sent(request) for request in llm.requests]
    assert (
        any(sent) and WEATHER in sent[0][0]
    )  # preconditions: additions went out, turn 1's picks include the weather tool
    assert [record.addition_names for record in baseline.requests] == sent


# ── 4. Worst-case admission: a request is sent only if its own worst case fits under the cap ─────────────────


def test_the_worst_case_of_a_request_whose_prefix_is_cached_prices_that_prefix_at_the_read_rate(smoke, prices):
    # sonnet-5-5 per MTok: input 2, 5m write 2.5, 1h write 4, cache read 0.10, output 10
    worst = smoke.worst_case_usd(
        prices, "claude-sonnet-5-5", prompt_tokens=20_000, cached_tokens=18_000, max_tokens=3_000, ttl="5m"
    )

    assert worst == pytest.approx((18_000 * 0.10 + 2_000 * 2.5 + 3_000 * 10.0) / 1e6)


@pytest.fixture
def weather_settings(deferred_settings):
    """The weather benchmark's settings: the cache lifetime of its AFTER arm and its one reply ceiling."""
    return deferred_settings.model_copy(update={"prompt_cache_ttl": "5m", "max_tokens": 3000})


@pytest.fixture
def ten_thousand_token_prompts(monkeypatch):
    """The fake token counter answers 10,000 for every prompt."""
    monkeypatch.setattr(Transport, "fixed", 10_000)


async def test_a_request_whose_worst_case_passes_the_cap_is_refused_before_it_is_sent(
    smoke, weather_settings, session_manager, cost_tracker, prices, ten_thousand_token_prompts
):
    # request 1 is priced as a cold write: 10,000 x $2.5 + 3,000 x $10 per MTok = $0.0550, and the cap is $0.05
    gate = smoke.RequestGate(60, 0.05)

    baseline, llm = await _run(
        smoke, weather_settings, _weather_chain(), session_manager, cost_tracker, prices, gate=gate
    )

    assert llm.requests == []  # not one paid request reached the API
    assert len(llm.counts) == 1  # the free count of its prompt did
    assert "a request with a worst case $0.0550 would pass the spend cap of $0.05" in baseline.refused
    assert baseline.requests == []


# The fake counter answers 10,000 for every prompt; request 1 writes 4,712 tokens and costs $0.0182, each later one
# reads the whole previous prompt and costs about $0.0011. A request priced cold has a worst case of $0.0550
# (10,000 x $2.5 + 3,000 x $10 per MTok). With 4,712 of its tokens known to be read: $0.0437.


async def test_a_request_is_priced_cold_when_the_request_before_it_read_nothing_from_the_cache(
    smoke, weather_settings, session_manager, cost_tracker, prices, ten_thousand_token_prompts
):
    # request 1 wrote its whole prompt and read none of it: nothing is known to be read by request 2, whose worst case
    # is $0.0550 and $0.0182 + $0.0550 passes the cap of $0.07
    gate = smoke.RequestGate(60, 0.07)

    baseline, llm = await _run(
        smoke, weather_settings, _weather_chain(), session_manager, cost_tracker, prices, gate=gate
    )

    assert len(llm.requests) == 1  # request 1 only
    assert "a request with a worst case $0.0550 would pass the spend cap of $0.07" in baseline.refused


async def test_a_request_prices_as_reads_only_what_the_request_before_it_read(
    smoke, weather_settings, session_manager, cost_tracker, prices, ten_thousand_token_prompts
):
    # From request 3 on the request before it has read 4,712 tokens: worst case $0.0437, and the seventh still fits
    # ($0.0235 spent + $0.0437); priced cold, request 3 would not ($0.0192 + $0.0550 > $0.074)
    gate = smoke.RequestGate(60, 0.074)

    baseline, llm = await _run(
        smoke, weather_settings, _weather_chain(), session_manager, cost_tracker, prices, gate=gate
    )

    assert baseline.refused == ""
    assert len(llm.requests) == 7 and len(llm.counts) == 7 + 8  # a count before each request, then the 8 of the split


async def test_a_cache_entry_older_than_its_lifetime_is_not_counted_as_read(
    smoke, weather_settings, session_manager, cost_tracker, prices, ten_thousand_token_prompts, monkeypatch
):
    # the same run as above, but five minutes and a second pass between request 2 and request 3: the 5-minute entry
    # the previous request read has expired, so request 3 is priced cold and refused
    ticks = [0]

    def clock() -> float:  # request 1 finishes, request 2 is checked and finishes (all at 0), then time has passed
        ticks[0] += 1
        return 0.0 if ticks[0] <= 3 else 301.0

    monkeypatch.setattr(smoke, "_clock", clock)
    gate = smoke.RequestGate(60, 0.074)

    baseline, llm = await _run(
        smoke, weather_settings, _weather_chain(), session_manager, cost_tracker, prices, gate=gate
    )

    assert len(llm.requests) == 2
    assert "a request with a worst case $0.0550 would pass the spend cap of $0.07" in baseline.refused


# ── 5. The command line: --script weather ────────────────────────────────────────────────────────────────────


def _planned(out: str) -> list[str]:
    return [line.split(" check=")[1].split(" ")[0] for line in out.splitlines() if "check=cost-baseline" in line]


def test_the_weather_dry_run_plans_each_paid_request_behind_its_own_free_count_and_names_its_cap(
    smoke, capsys, deferred_settings
):
    code = smoke.main(["--cost-baseline", "--script", "weather", "--dry-run"], settings=deferred_settings)

    out = capsys.readouterr().out
    assert code == 0
    labels = _planned(out)
    # turns 1 to 4 may call the weather tool (one more request each), turn 5 may not
    paid = ["turn-1", "turn-1-tool-result", "turn-2", "turn-2-tool-result", "turn-3", "turn-3-tool-result"]
    paid += ["turn-4", "turn-4-tool-result", "turn-5"]
    expected = [label for name in paid for label in (f"precount-{name}", name)]
    assert labels[: len(expected)] == [f"cost-baseline/{name}" for name in expected]
    assert len(labels) == len(expected) + 8  # then the eight counts of the split
    assert "or $0.12; nothing was sent" in out
    assert "26 requests (17 free token counts; bound: 40 requests)" in out  # a count before each of the 9, and 8


def test_the_weather_script_is_not_judged_against_the_baseline(smoke, capsys, reference, deferred_settings):
    with pytest.raises(SystemExit) as stop:
        smoke.main(
            ["--cost-baseline", "--script", "weather", "--compare", str(reference), "--dry-run"],
            settings=deferred_settings,
        )

    assert stop.value.code == 2
    assert "--script weather judges no target of D7: not together with --compare" in capsys.readouterr().err


def test_a_weather_run_bounds_its_replies_saves_its_script_and_judges_nothing(
    smoke, capsys, monkeypatch, tmp_path, weather_settings, session_manager, cost_tracker, prices
):
    builder = _cli(smoke, monkeypatch, prices, weather_settings, _weather_chain(), session_manager, cost_tracker)
    out = tmp_path / "out"

    code = smoke.main(
        ["--cost-baseline", "--script", "weather", "--out-dir", str(out)],
        settings=weather_settings,
        build_core=builder,
    )

    printed = capsys.readouterr().out
    assert code == 0, printed
    assert "total, 5 turns / 7 requests: " in printed
    assert "final targets" not in printed
    assert os.environ["PINCER_MAX_TOKENS"] == "3000"  # the ceiling of one reply, set before the settings are read
    (path,) = out.glob("baseline-*.json")
    document = json.loads(path.read_text())
    assert document["final_targets"] is None
    assert document["meta"]["script"] == "weather" and document["meta"]["max_tokens"] == 3000
    assert document["meta"]["max_cost_usd"] == 0.12
    assert WEATHER in document["requests"][0]["addition_names"][0]


def _chain_ending_with(last: tuple[Any, str]) -> list[Any]:
    chain = _weather_chain()
    return [*chain[:-1], _steps(*[([text("x")], "end_turn")] * 6, last)[-1]]


def test_a_weather_run_with_a_reply_cut_off_at_max_tokens_is_invalid_and_still_saved(
    smoke, capsys, monkeypatch, tmp_path, weather_settings, session_manager, cost_tracker, prices
):
    scripted = _chain_ending_with(([text("Cold and")], "max_tokens"))
    builder = _cli(smoke, monkeypatch, prices, weather_settings, scripted, session_manager, cost_tracker)
    out = tmp_path / "out"

    code = smoke.main(
        ["--cost-baseline", "--script", "weather", "--out-dir", str(out)], settings=weather_settings, build_core=builder
    )

    printed = capsys.readouterr().out
    assert "total, 5 turns / 7 requests: " in printed  # precondition: the whole conversation ran
    assert code == 1
    assert "INVALID: request 7 stopped on max_tokens" in printed
    assert len(list(out.glob("baseline-*.json"))) == 1


def test_a_weather_run_that_did_not_start_from_a_cold_cache_is_invalid(
    smoke, capsys, monkeypatch, tmp_path, weather_settings, session_manager, cost_tracker, prices
):
    chain = _weather_chain()
    blocks, stop, _ = chain[0]
    chain[0] = (blocks, stop, _usage(w5=700, w1=4000, read=500, out=40, uncached=12))
    builder = _cli(smoke, monkeypatch, prices, weather_settings, chain, session_manager, cost_tracker)

    code = smoke.main(
        ["--cost-baseline", "--script", "weather", "--out-dir", str(tmp_path / "out")],
        settings=weather_settings,
        build_core=builder,
    )

    assert code == 1
    assert "INVALID: request 1 was not a cold start (it read 500 tokens)" in capsys.readouterr().out


# ── 6. --selection-check --script weather: turn 1's list, and what the later turns would append ──────────────


def test_the_weather_selection_check_says_what_each_later_turn_would_append_on_the_user_text_alone(
    smoke, capsys, monkeypatch, tmp_path, deferred_settings, session_manager, cost_tracker, prices
):
    builder, argv = _selection_check(
        smoke, monkeypatch, prices, deferred_settings, session_manager, cost_tracker, tmp_path, Memory(ForecastIndex())
    )

    code = smoke.main([*argv, "--script", "weather"], settings=deferred_settings, build_core=builder)

    printed = capsys.readouterr().out
    assert code == 0, printed
    assert f"selection check: turn 1's list holds 4 tools ({WEATHER} among them)" in printed
    assert (
        "predicted from the user text alone: turn 2 appends 1: t6; turn 3 appends 0: -; "
        "turn 4 appends 0: -; turn 5 appends 0: -"
    ) in printed
    assert builder.llm.requests == [] and builder.llm.counts == []  # type: ignore[union-attr]


def test_the_weather_selection_check_fails_when_turn_1_would_not_be_offered_the_weather_tool(
    smoke, capsys, monkeypatch, tmp_path, deferred_settings, session_manager, cost_tracker, prices
):
    builder, argv = _selection_check(
        smoke, monkeypatch, prices, deferred_settings, session_manager, cost_tracker, tmp_path, SilentMemory()
    )

    code = smoke.main([*argv, "--script", "weather"], settings=deferred_settings, build_core=builder)

    assert code == 1
    assert "no tool starting 'openweathermap__' is in it" in capsys.readouterr().out


# ── 7. Tail reads: was the end of the previous request read back? ────────────────────────────────────────────


def _record(smoke, turn, *, read, w5, tail, names=(), uncached=2):
    """A request record whose prompt ends with `tail` ("addition", "tool_result" or "user"); `names` is every addition
    message of the request (a tuple of tool-name tuples)."""
    usage = smoke.TokenUsage(uncached, w5, 0, read, 50)
    last = {
        "addition": {"role": "system", "blocks": [["tool_addition", 1]]},
        "tool_result": {"role": "user", "blocks": [["tool_result", 1]]},
        "user": {"role": "user", "blocks": [["text", 2]]},
    }[tail]
    return smoke.RequestRecord(
        turn=turn,
        usage=usage,
        cost_usd=0.0,
        tools_called=(),
        stop_reason="end_turn",
        thinking_dropped=0,
        raw_usage={},
        tools_count=13,
        tools_sha256="t",
        system_sha256="s",
        additions=sum(len(group) for group in names),
        addition_names=tuple(names),
        layout={"messages": [{"role": "user", "blocks": [["text", 2]]}, last]},
    )


def _first(smoke, tail="addition", names=(("a", "b", "c"),)):
    return _record(smoke, 1, read=0, w5=1000, tail=tail, names=names)  # a prompt of 1,002 tokens


@pytest.mark.parametrize("new", [(), ("d", "e")], ids=["no new addition", "a new addition"])
def test_a_request_that_does_not_read_the_addition_the_request_before_it_ended_with_says_how_much(smoke, new):
    # request 1 ended with its addition and was answered in text; request 2 read 800 of its 1,002 tokens
    names = (("a", "b", "c"), new) if new else (("a", "b", "c"),)
    second = _record(smoke, 2, read=800, w5=400, tail="addition" if new else "user", names=names)

    (read,) = smoke.tail_reads([_first(smoke), second])

    assert (read.request, read.turn, read.previous_tail) == (2, 2, "addition")
    assert read.new_tools == len(new)
    assert (read.previous_prompt, read.read, read.unread) == (1002, 800, 202)


def test_a_request_that_reads_the_whole_previous_prompt_leaves_nothing_unread(smoke):
    first = _first(smoke, tail="tool_result")
    second = _record(smoke, 2, read=1002, w5=100, tail="user")

    (read,) = smoke.tail_reads([first, second])

    assert (read.previous_tail, read.unread) == ("tool_result", 0)


def test_a_request_without_a_layout_has_an_unknown_tail_and_still_reports_what_it_read(smoke):
    first = _first(smoke)
    first.layout = {}
    second = _record(smoke, 2, read=1002, w5=0, tail="user", names=first.addition_names)

    (read,) = smoke.tail_reads([first, second])

    assert (read.previous_tail, read.unread) == ("unknown", 0)
    assert read.new_tools == 0


def _rendered(smoke, settings, requests):
    meta = {
        "model": "claude-sonnet-5-5",
        "effort": "medium",
        "thinking": "adaptive",
        "nonce": "n0nce",
        "source": {"head": "abc1234", "base": "def5678", "src_identical": False},
    }
    return smoke.render_baseline(smoke.Baseline(requests=requests), settings, meta)


def test_a_run_prints_what_each_request_read_of_the_end_of_the_one_before(smoke, deferred_settings):
    first = _first(smoke)
    second = _record(smoke, 2, read=800, w5=400, tail="addition", names=(("a", "b", "c"), ("d", "e")))
    third = _record(smoke, 3, read=1202, w5=100, tail="user", names=second.addition_names)

    lines = _rendered(smoke, deferred_settings, [first, second, third])

    assert "tail reads (what a request read of the end of the request before it):" in lines
    assert (
        "  request 2 (turn 2): the previous request ended with an addition; this one surfaces 2 tools; "
        "read 800 of 1,002 tokens of the previous prompt: 202 UNREAD"
    ) in lines
    assert (
        "  request 3 (turn 3): the previous request ended with an addition; this one surfaces 0 tools; "
        "read 1,202 of 1,202 tokens of the previous prompt: read back"
    ) in lines


def test_a_run_without_additions_prints_no_tail_reads(smoke, deferred_settings):
    first = _record(smoke, 1, read=0, w5=1000, tail="user")
    second = _record(smoke, 2, read=1002, w5=100, tail="user")

    assert not [line for line in _rendered(smoke, deferred_settings, [first, second]) if "tail reads" in line]


def test_an_explicit_cap_replaces_the_weather_runs_own(smoke, capsys, deferred_settings):
    code = smoke.main(
        ["--cost-baseline", "--script", "weather", "--max-cost", "0.2", "--dry-run"], settings=deferred_settings
    )

    assert code == 0
    assert "or $0.20; nothing was sent" in capsys.readouterr().out


def test_a_script_goes_with_a_baseline_or_a_selection_check(smoke, capsys, deferred_settings):
    with pytest.raises(SystemExit) as stop:
        smoke.main(["--script", "weather", "--dry-run"], settings=deferred_settings)

    assert stop.value.code == 2
    assert "--script goes with --cost-baseline or --selection-check" in capsys.readouterr().err


# ── 8. Every run is a new conversation: a second run in the same database must not inherit the first ─────────


async def test_a_second_baseline_in_the_same_database_starts_a_new_conversation(
    smoke, weather_settings, session_manager, cost_tracker, prices
):
    await _run(smoke, weather_settings, _weather_chain(), session_manager, cost_tracker, prices, nonce="first")

    baseline, llm = await _run(
        smoke, weather_settings, _weather_chain(), session_manager, cost_tracker, prices, nonce="second"
    )

    assert len(baseline.requests) == 7  # precondition: the second run ran to the end
    first = llm.requests[0]
    roles = [message["role"] for message in first["messages"]]
    assert roles.count("assistant") == 0 and roles.count("user") == 1  # one user message: turn 1's, nothing older
    assert _tool_results(first) == []
    assert baseline.requests[0].additions == _additions_sent(first)  # only the picks of this conversation's turn 1


def _additions_sent(request: dict[str, Any]) -> int:
    return sum(len(group) for group in _addition_names_sent(request))


async def test_a_second_compaction_pair_in_the_same_database_starts_a_new_conversation(
    smoke, deferred_settings, session_manager, cost_tracker, prices
):
    settings = deferred_settings.model_copy(
        update={"reasoning_effort": "high", "compact_at_tokens": 2000, "compact_to_tokens": 1000}
    )
    await _pair(smoke, settings, _pair_script(), session_manager, cost_tracker, prices, nonce="first")

    pair, llm, _ = await _pair(smoke, settings, _pair_script(), session_manager, cost_tracker, prices, nonce="second")

    assert len(llm.requests) == 5  # precondition: the second pair ran to the end
    first = [message["role"] for message in llm.requests[0]["messages"]]
    assert first.count("user") == 1 and first.count("assistant") == 0  # turn 1's prompt alone, nothing older


def test_a_saved_run_records_the_session_it_ran_in(
    smoke, capsys, monkeypatch, tmp_path, weather_settings, session_manager, cost_tracker, prices
):
    builder = _cli(smoke, monkeypatch, prices, weather_settings, _weather_chain(), session_manager, cost_tracker)
    out = tmp_path / "out"

    code = smoke.main(
        ["--cost-baseline", "--script", "weather", "--out-dir", str(out)], settings=weather_settings, build_core=builder
    )

    assert code == 0, capsys.readouterr().out
    (path,) = out.glob("baseline-*.json")
    meta = json.loads(path.read_text())["meta"]
    assert meta["session_key"] == f"baseline:baseline-user:{meta['nonce']}"


# ── 9. A dry run sends nothing and needs no network ──────────────────────────────────────────────────────────


def test_the_cache_probe_dry_run_is_offline_unless_it_is_asked_to_count_prompts(
    smoke, capsys, monkeypatch, deferred_settings, prices
):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    build = _provider_builder(deferred_settings, [])

    code = smoke.main(["--cache-probe", "--dry-run"], settings=deferred_settings, build=build)

    out = capsys.readouterr().out
    assert code == 0
    assert build.llm.requests == [] and build.llm.counts == []  # not one request, not even a free count
    assert [line for line in out.splitlines() if ": messages:" in line]  # the layouts are still printed, offline
    assert "prompt tokens, worst case" not in out and "the sum of the worst cases" not in out
    assert "prompt tokens and worst cases are not counted offline (add --count-prompts" in out
    assert out.rstrip().endswith("nothing was sent")


@pytest.mark.parametrize(
    "argv",
    [
        ["--dry-run"],
        ["--cost-baseline", "--dry-run"],
        ["--cost-baseline", "--turns", "2", "--dry-run"],
        ["--cost-baseline", "--script", "weather", "--dry-run"],
        ["--compaction-pair", "--dry-run"],
        ["--rejection-probe", "--dry-run"],
        ["--deferred-probe", "--dry-run"],
        ["--deferred-probe", "--count-only", "--dry-run"],
        ["--cache-probe", "--dry-run"],
    ],
    ids=lambda argv: " ".join(argv),
)
def test_a_dry_run_makes_no_http_request_whatever_it_plans(smoke, capsys, monkeypatch, deferred_settings, prices, argv):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    # the default provider builder is the real one: any request it made would reach the guard of this module's autouse
    # fixture and raise

    code = smoke.main(argv, settings=deferred_settings)

    out = capsys.readouterr().out
    assert code == 0, out
    assert "nothing was sent" in out


def test_count_prompts_goes_with_a_cache_probe_dry_run(smoke, capsys, deferred_settings):
    for argv in (
        ["--count-prompts"],
        ["--cache-probe", "--count-prompts"],
        ["--cost-baseline", "--dry-run", "--count-prompts"],
    ):
        with pytest.raises(SystemExit) as stop:
            smoke.main(argv, settings=deferred_settings)

        assert stop.value.code == 2
        assert "--count-prompts goes with --cache-probe --dry-run" in capsys.readouterr().err


# ── 10. A saved file carries no configured key, whatever text the API's refusal echoed ───────────────────────

KEY = "sk-ant-api03-SECRETSECRETSECRET"


@pytest.fixture
def keyed_settings(deferred_settings):
    return deferred_settings.model_copy(update={"anthropic_api_key": SecretStr(KEY)})


def _saved(smoke, name, settings, tmp_path):
    """Save one run whose error texts all echo the configured key, and return the text of the file written."""
    echoed = f"HTTP 400: invalid x-api-key {KEY}"
    record = _record(smoke, 1, read=0, w5=100, tail="user")
    meta = {"nonce": "n0nce"}
    out = tmp_path / "out"
    if name == "baseline":
        baseline = smoke.Baseline(requests=[record], refused=echoed)
        baseline.selection = smoke.SelectionCheck(applies=True, detail=f"the tool index was not ready ({echoed})")
        path = smoke.save_baseline(baseline, meta, out, settings)
    elif name == "pair":
        pair = smoke.CompactionPair(
            steps=[smoke.PairStep("compaction", None, error=echoed)], rejection=echoed, agent_error=echoed
        )
        path = smoke.save_pair(pair, meta, out, settings)
    elif name == "rejection probe":
        probe = smoke.RejectionProbe(results=[smoke.RejectionResult("control", 400, echoed)])
        path = smoke.save_rejection_probe(probe, meta, out, settings)
    else:
        probe = smoke.CacheProbe(chains=[smoke.CacheChain("p1", "label", record, None, echoed)])
        path = smoke.save_cache_probe(probe, meta, out, settings)
    return path.read_text()


@pytest.mark.parametrize("name", ["baseline", "pair", "rejection probe", "cache probe"])
def test_a_saved_run_never_carries_a_configured_key_an_error_text_echoed(smoke, keyed_settings, tmp_path, name):
    saved = _saved(smoke, name, keyed_settings, tmp_path)

    assert "invalid x-api-key <redacted>" in saved  # the wording is kept, the key is not
    assert KEY not in saved


AWKWARD_KEYS = ['sk-ant-"quoted"-KEYKEYKEY', "sk-ant-back\\slash-KEYKEYKEY", "sk-ant-caf\u00e9-\u2603-KEYKEYKEY"]


@pytest.mark.parametrize("key", AWKWARD_KEYS, ids=["quote", "backslash", "unicode"])
def test_a_key_that_json_escapes_is_still_redacted_in_a_saved_run(smoke, deferred_settings, tmp_path, key):
    """The text is redacted before it is dumped: a key with a quote, a backslash or a non-ASCII character is written
    escaped by `json.dumps`, where a replace on the dumped text would no longer find it."""
    settings = deferred_settings.model_copy(update={"anthropic_api_key": SecretStr(key)})
    path = tmp_path / "run.json"

    smoke.write_json(
        path, {"refused": f"HTTP 400: invalid x-api-key {key}", "nested": [{"detail": f"({key})"}]}, settings
    )

    saved = path.read_text()
    loaded = json.loads(saved)
    assert loaded["refused"] == "HTTP 400: invalid x-api-key <redacted>"  # the wording is kept, the key is not
    assert loaded["nested"] == [{"detail": "(<redacted>)"}]
    assert "KEYKEYKEY" not in saved and json.dumps(key)[1:-1] not in saved


def test_a_cache_probe_whose_refusal_echoes_the_key_prints_and_saves_it_redacted(
    smoke, capsys, monkeypatch, tmp_path, keyed_settings, prices
):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    monkeypatch.setattr(smoke, "source_state", lambda repo: {"head": "abc1234", "base": "def5678"})
    build = _provider_builder(keyed_settings, _cp_script(c1_b=Reject(400, f"invalid x-api-key {KEY}")))

    smoke.main(["--cache-probe", "--out-dir", str(tmp_path / "out")], settings=keyed_settings, build=build)

    printed = capsys.readouterr().out
    (path,) = (tmp_path / "out").glob("cache-probe-*.json")
    assert "invalid x-api-key <redacted>" in printed and KEY not in printed
    assert "invalid x-api-key <redacted>" in path.read_text() and KEY not in path.read_text()


def test_a_rejection_probe_whose_control_is_refused_with_the_key_prints_and_saves_it_redacted(
    smoke, capsys, monkeypatch, tmp_path, keyed_settings, prices
):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    monkeypatch.setattr(smoke, "source_state", lambda repo: {"head": "abc1234", "base": "def5678"})
    build = _provider_builder(keyed_settings, [Reject(401, f"invalid x-api-key {KEY}")])

    code = smoke.main(["--rejection-probe", "--out-dir", str(tmp_path / "out")], settings=keyed_settings, build=build)

    printed = capsys.readouterr().out
    (path,) = (tmp_path / "out").glob("rejections-*.json")
    assert code == 1 and "rejection probe: INVALID" in printed  # precondition: the control was refused
    assert "invalid x-api-key <redacted>" in printed and KEY not in printed
    assert "invalid x-api-key <redacted>" in path.read_text() and KEY not in path.read_text()


def test_a_saved_pair_records_the_session_it_ran_in(
    smoke, capsys, monkeypatch, tmp_path, deferred_settings, session_manager, cost_tracker, prices
):
    settings = deferred_settings.model_copy(
        update={"reasoning_effort": "high", "compact_at_tokens": 2000, "compact_to_tokens": 1000}
    )
    builder = _cli(smoke, monkeypatch, prices, settings, _pair_script(), session_manager, cost_tracker)
    out = tmp_path / "out"

    code = smoke.main(["--compaction-pair", "--out-dir", str(out)], settings=settings, build_core=builder)

    assert code == 0, capsys.readouterr().out
    (path,) = out.glob("pair-*.json")
    meta = json.loads(path.read_text())["meta"]
    assert meta["session_key"] == f"baseline:baseline-user:{meta['nonce']}"


def test_a_cache_probe_whose_first_request_is_refused_with_the_key_prints_the_verdict_redacted(
    smoke, capsys, monkeypatch, tmp_path, keyed_settings, prices
):
    monkeypatch.setattr(smoke, "load_price_table", lambda: prices)
    monkeypatch.setattr(smoke, "source_state", lambda repo: {"head": "abc1234", "base": "def5678"})
    build = _provider_builder(keyed_settings, [Reject(401, f"invalid x-api-key {KEY}")])

    code = smoke.main(["--cache-probe", "--out-dir", str(tmp_path / "out")], settings=keyed_settings, build=build)

    printed = capsys.readouterr().out
    assert code == 1 and "cache probe: INVALID (chain p1 request A was refused: " in printed
    assert "invalid x-api-key <redacted>" in printed and KEY not in printed


# ── 11. A measurement runs on Anthropic alone: failover would send paid requests nobody counts ──────────────


class SpyCore:
    """`build_core=` that records the settings the core is built with, then builds the scripted one."""

    def __init__(self, inner):
        self.inner, self.settings = inner, []

    async def __call__(self, settings, out_dir, **options):
        self.settings.append(settings)
        return await self.inner(settings, out_dir, **options)


@pytest.fixture
def failover_settings(weather_settings):
    """Settings that would fail over to OpenAI when Anthropic errors."""
    return weather_settings.model_copy(update={"fallback_providers": ["openai"]})


def test_a_baseline_is_built_without_failover_and_the_run_says_which_it_dropped(
    smoke, capsys, monkeypatch, tmp_path, failover_settings, session_manager, cost_tracker, prices
):
    inner = _cli(smoke, monkeypatch, prices, failover_settings, _weather_chain(), session_manager, cost_tracker)
    spy = SpyCore(inner)
    out = tmp_path / "out"

    code = smoke.main(
        ["--cost-baseline", "--script", "weather", "--out-dir", str(out)], settings=failover_settings, build_core=spy
    )

    assert code == 0, capsys.readouterr().out
    assert [s.fallback_providers for s in spy.settings] == [[]]  # no request can leave through another provider
    (path,) = out.glob("baseline-*.json")
    assert json.loads(path.read_text())["meta"]["failover_disabled"] == ["openai"]


def test_a_compaction_pair_is_built_without_failover_and_the_run_says_which_it_dropped(
    smoke, capsys, monkeypatch, tmp_path, failover_settings, session_manager, cost_tracker, prices
):
    settings = failover_settings.model_copy(
        update={"reasoning_effort": "high", "compact_at_tokens": 2000, "compact_to_tokens": 1000}
    )
    spy = SpyCore(_cli(smoke, monkeypatch, prices, settings, _pair_script(), session_manager, cost_tracker))
    out = tmp_path / "out"

    code = smoke.main(["--compaction-pair", "--out-dir", str(out)], settings=settings, build_core=spy)

    assert code == 0, capsys.readouterr().out
    assert [s.fallback_providers for s in spy.settings] == [[]]
    (path,) = out.glob("pair-*.json")
    assert json.loads(path.read_text())["meta"]["failover_disabled"] == ["openai"]


# ── 12. The cache probe: its plan is what it really sends, and its ceiling is checked before anything is built ──

ALL_CHAINS = "c1,c2,c3,p1,p2,p3,p4,d,e,f,g,h"


def test_the_plan_of_all_twelve_chains_counts_the_free_token_counts_and_is_over_the_ceiling(
    smoke, capsys, deferred_settings
):
    code = smoke.main(["--cache-probe", "--cache-chains", ALL_CHAINS, "--dry-run"], settings=deferred_settings)

    out = capsys.readouterr().out
    assert code == 2  # a plan over the ceiling is not a plan a live run would be allowed to follow
    assert "48 requests (24 free token counts; bound: 40 requests)" in out


def test_a_live_cache_probe_over_the_ceiling_is_refused_before_a_provider_is_built(
    smoke, capsys, tmp_path, deferred_settings
):
    def never(*args):
        raise AssertionError("a provider was built")

    code = smoke.main(
        ["--cache-probe", "--cache-chains", ALL_CHAINS, "--out-dir", str(tmp_path / "out")],
        settings=deferred_settings,
        build=never,
    )

    assert code == 2
    assert "Refusing to run: 48 requests" in capsys.readouterr().err


def test_a_chain_named_twice_is_refused(smoke, capsys, deferred_settings):
    with pytest.raises(SystemExit) as stop:
        smoke.main(["--cache-probe", "--cache-chains", "p1,p2,p1", "--dry-run"], settings=deferred_settings)

    assert stop.value.code == 2
    assert "--cache-chains: repeated chain(s) p1" in capsys.readouterr().err


async def test_the_gate_counts_the_free_token_counts_as_requests(smoke, deferred_settings, prices):
    # chain p1 is a count and a paid request for A, then a count and a paid request for B: four requests. A ceiling of
    # three stops it before B is sent.
    probe, llm, _ = await _cache_probe(
        smoke, deferred_settings, _cp_script(), prices, chains=["p1"], gate=smoke.RequestGate(3, 5.0)
    )

    assert len(llm.requests) == 1 and probe.verdict == "INCOMPLETE"
    assert "request limit of 3 reached" in probe.refused


def test_a_request_that_follows_one_the_api_refused_is_known_to_read_nothing(smoke):
    refused = smoke.CapturedCall({}, None, finished=smoke._clock())  # no message: the API refused it, a moment ago

    assert smoke._certain_read(None, "5m") == 0
    assert smoke._certain_read(refused, "5m") == 0


# ── 13. The real router: a measurement's core has no failover whatever the environment or a .env says ─────────


@pytest.fixture
def dotenv_with_failover(monkeypatch, tmp_path):
    """A working directory whose .env configures a failover to OpenAI, and no such variable in the environment: what a
    developer's checkout looks like."""
    from pincer.config import Settings, get_settings

    (tmp_path / ".env").write_text(
        "PINCER_ANTHROPIC_API_KEY=sk-ant-test0000\nPINCER_OPENAI_API_KEY=sk-test0000\nPINCER_FALLBACK_PROVIDERS=openai\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", (".env",))  # the conftest disarms it: arm it again
    for name in ("PINCER_FALLBACK_PROVIDERS", "PINCER_ANTHROPIC_API_KEY", "PINCER_OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    assert get_settings().fallback_providers == ["openai"]  # precondition: the .env is read, the failover is on
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _real_router_failovers(smoke, monkeypatch, tmp_path, settings):
    """Build the core through `build_real_core` with `_build_core` replaced by a function that makes the real router
    the way `pincer.cli.run._build_core` does (`LLMRouter()`), and return what that router has configured."""
    from types import SimpleNamespace

    from pincer.config import get_settings
    from pincer.llm.router import LLMRouter

    get_settings()  # something earlier in the process has read the settings: they are cached, with the failover
    seen: dict[str, Any] = {}

    async def noop() -> None:
        return None

    async def fake_build_core(settings_):
        router = LLMRouter()
        seen["failovers"] = list(router._settings.fallback_providers)
        return SimpleNamespace(
            agent=SimpleNamespace(tool_selector=None, _compactor="compactor"),
            tools=None,
            mcp_manager=None,
            memory_store=None,
            cost_tracker=SimpleNamespace(close=noop),
            session_mgr=SimpleNamespace(close=noop),
            llm=SimpleNamespace(close=noop),
        )

    monkeypatch.setattr("pincer.cli.run._build_core", fake_build_core)
    monkeypatch.setattr("pincer.cli.run._register_channel_bound_tools", lambda *args: None)
    await smoke.build_real_core(settings, tmp_path)
    return seen["failovers"]


async def test_the_real_core_is_built_with_a_router_that_has_no_failover_even_when_a_dotenv_sets_one(
    smoke, monkeypatch, tmp_path, deferred_settings, dotenv_with_failover
):
    assert await _real_router_failovers(smoke, monkeypatch, tmp_path, deferred_settings) == []


async def test_the_failover_override_does_not_outlive_the_build(
    smoke, monkeypatch, tmp_path, deferred_settings, dotenv_with_failover
):
    from pincer.config import get_settings

    await _real_router_failovers(smoke, monkeypatch, tmp_path, deferred_settings)

    assert "PINCER_FALLBACK_PROVIDERS" not in os.environ  # the variable is back as it was: unset
    assert get_settings().fallback_providers == ["openai"]  # and settings are read afresh: the .env is in force again


async def test_a_failover_set_in_the_environment_is_dropped_and_restored_too(
    smoke, monkeypatch, tmp_path, deferred_settings, dotenv_with_failover
):
    from pincer.config import get_settings

    monkeypatch.setenv("PINCER_FALLBACK_PROVIDERS", "openai")
    monkeypatch.setenv("PINCER_ANTHROPIC_API_KEY", "sk-ant-test0000")
    get_settings.cache_clear()

    assert await _real_router_failovers(smoke, monkeypatch, tmp_path, deferred_settings) == []
    assert os.environ["PINCER_FALLBACK_PROVIDERS"] == "openai"  # restored to what it was
