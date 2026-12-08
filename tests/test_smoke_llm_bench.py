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
from anthropic_sse import ScriptedAnthropic, text, tool_use
from test_smoke_llm_baseline import _usage
from test_smoke_llm_final import (
    REFERENCE,
    SONNET,
    WEATHER,
    Memory,
    SilentIndex,
    Transport,
    WordIndex,
    _cli,
    _core,
    _no_network,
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


async def _run(smoke, settings, scripted, session_manager, cost_tracker, prices, *, script=None, gate=None, **kw):
    async with ScriptedAnthropic(settings, scripted) as llm:
        core = await _core(smoke, settings, llm, session_manager, cost_tracker)
        baseline = await smoke.run_baseline(
            core,
            settings,
            gate=gate or smoke.RequestGate(60, 5.0),
            nonce="n0nce",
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


async def test_a_request_that_follows_another_is_priced_with_that_requests_prompt_as_a_cache_read(
    smoke, weather_settings, session_manager, cost_tracker, prices, ten_thousand_token_prompts
):
    # Priced cold, each later request has a worst case of $0.0550 and the second would be refused (request 1 cost
    # $0.0182, and $0.0182 + $0.0550 > $0.07). With the 4,712 tokens of the request before it read at $0.10 per
    # MTok it is $0.0437, and the seventh still fits: $0.0236 spent + $0.0437 < $0.07.
    gate = smoke.RequestGate(60, 0.07)

    baseline, llm = await _run(
        smoke, weather_settings, _weather_chain(), session_manager, cost_tracker, prices, gate=gate
    )

    assert baseline.refused == ""
    assert len(llm.requests) == 7 and len(llm.counts) == 7 + 8  # a count before each request, then the 8 of the split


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
