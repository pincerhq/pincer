"""Tests for MCP sampling handler."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from pincer.exceptions import LLMError
from pincer.llm.base import BaseLLMProvider, LLMMessage, LLMResponse, MessageRole
from pincer.mcp.sampling import (
    SamplingFailedError,
    SamplingHandler,
    SamplingRefusedError,
    SamplingReply,
    _DailyBudgetTracker,
    build_agent_backend,
)


async def _answer(handler: SamplingHandler, messages: list, model: str | None = None) -> str:  # type: ignore[type-arg]
    """The reply's text, or the refusal's reason."""
    try:
        return (await handler.sample(messages, model=model)).text
    except SamplingRefusedError as e:
        return e.reply


# ── _DailyBudgetTracker ───────────────────────────────────────────────────────


def test_budget_tracker_initial():
    tracker = _DailyBudgetTracker(budget=5.0)
    assert tracker.remaining() == pytest.approx(5.0)
    assert not tracker.exhausted


def test_budget_tracker_record_and_remaining():
    tracker = _DailyBudgetTracker(budget=5.0)
    tracker.record(1.0)
    assert tracker.remaining() == pytest.approx(4.0)


def test_budget_tracker_exhausted():
    tracker = _DailyBudgetTracker(budget=1.0)
    tracker.record(1.5)
    assert tracker.exhausted
    assert tracker.remaining() == 0.0


def test_budget_tracker_reset_on_new_day():
    tracker = _DailyBudgetTracker(budget=5.0)
    tracker.record(3.0)
    # Force a "new day" by manipulating the internal day counter
    tracker._day = -1
    # remaining() triggers reset
    assert tracker.remaining() == pytest.approx(5.0)


# ── SamplingHandler ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sampling_disabled_by_default():
    handler = SamplingHandler()
    with pytest.raises(SamplingRefusedError, match="disabled"):
        await handler.sample([{"role": "user", "content": "hello"}])


@pytest.mark.asyncio
async def test_sampling_no_backend():
    handler = SamplingHandler(enabled=True, llm_backend=None)
    assert not handler.answers
    with pytest.raises(SamplingRefusedError, match="no LLM backend"):
        await handler.sample([])


@pytest.mark.asyncio
async def test_sampling_routes_to_llm():
    mock_backend = AsyncMock()
    mock_backend.complete = AsyncMock(return_value=SamplingReply("The answer is 42."))

    handler = SamplingHandler(
        llm_backend=mock_backend,
        enabled=True,
        budget_per_day=10.0,
    )
    reply = await handler.sample([{"role": "user", "content": "What is the answer?"}])
    assert reply.text == "The answer is 42."
    mock_backend.complete.assert_called_once()


@pytest.mark.asyncio
async def test_sampling_respects_budget():
    mock_backend = AsyncMock()
    mock_backend.complete = AsyncMock(return_value=SamplingReply("x" * 100))

    handler = SamplingHandler(
        llm_backend=mock_backend,
        enabled=True,
        budget_per_day=0.0,  # zero budget → exhausted immediately
    )
    with pytest.raises(SamplingRefusedError, match="budget exhausted"):
        await handler.sample([])
    mock_backend.complete.assert_not_called()


@pytest.mark.asyncio
async def test_sampling_tracks_spend():
    mock_backend = AsyncMock()
    mock_backend.complete = AsyncMock(return_value=SamplingReply("x" * 40000))  # many chars

    handler = SamplingHandler(
        llm_backend=mock_backend,
        enabled=True,
        budget_per_day=100.0,
        cost_per_token=0.01,
    )
    initial_budget = handler.budget_remaining
    await handler.sample([])
    # Budget should decrease after a call
    assert handler.budget_remaining < initial_budget


async def test_the_backends_priced_cost_counts_against_the_budget():
    """A large prompt with a one-word reply still spends what the call cost."""
    backend = AsyncMock()
    backend.complete = AsyncMock(return_value=SamplingReply("ok", cost_usd=0.6))
    handler = SamplingHandler(llm_backend=backend, enabled=True, budget_per_day=1.0)

    await handler.sample([{"role": "user", "content": "hi"}])
    assert handler.budget_remaining == pytest.approx(0.4)
    await handler.sample([{"role": "user", "content": "hi"}])
    with pytest.raises(SamplingRefusedError, match="budget exhausted"):
        await handler.sample([{"role": "user", "content": "hi"}])


async def test_without_a_priced_cost_the_estimate_counts_the_prompt_too():
    backend = AsyncMock()
    backend.complete = AsyncMock(return_value=SamplingReply("ok"))
    handler = SamplingHandler(llm_backend=backend, enabled=True, budget_per_day=100.0, cost_per_token=0.01)

    await handler.sample([{"role": "user", "content": "x" * 4000}], system="y" * 400)

    assert 100.0 - handler.budget_remaining >= (4000 + 400) / 4 * 0.01


@pytest.mark.asyncio
async def test_sampling_llm_error_is_a_failure_not_a_refusal():
    mock_backend = AsyncMock()
    mock_backend.complete = AsyncMock(side_effect=RuntimeError("LLM failure"))

    handler = SamplingHandler(
        llm_backend=mock_backend,
        enabled=True,
        budget_per_day=10.0,
    )
    with pytest.raises(SamplingFailedError) as raised:
        await handler.sample([])
    assert raised.value.reply == "[Sampling error: the request failed]"


# ── AgentLLMBackend, over a real LLMRouter (issue #350) ──────────────────────


class _Leaf(BaseLLMProvider):
    """One provider of the router's pool: answers as `model` by default, or fails."""

    def __init__(self, name: str, model: str, *, fails: bool = False, text: str = "sampled", stop: str = "") -> None:
        self.name, self.model, self.fails, self.text = name, model, fails, text
        self.stop = stop or "end_turn"
        self.calls: list[dict] = []  # type: ignore[type-arg]

    async def complete(self, messages, tools=None, model=None, **kwargs):  # type: ignore[no-untyped-def, override]
        self.calls.append({"messages": messages, "tools": tools, "model": model, **kwargs})
        if self.fails:
            raise LLMError(f"{self.name} is down")
        sent = model or self.model
        return LLMResponse(
            content=self.text,
            model=f"{sent}-snapshot",
            provider=self.name,
            request_model=sent,
            input_tokens=1_000,
            output_tokens=5,
            stop_reason=self.stop,
        )

    async def close(self) -> None: ...


def _router(monkeypatch, settings, *leaves):  # type: ignore[no-untyped-def]
    """The real router over `leaves`, one per configured provider."""
    from pincer.llm.router import LLMRouter

    monkeypatch.setattr("pincer.llm.router.get_settings", lambda: settings)
    router = LLMRouter()
    router._pool = {leaf.name: leaf for leaf in leaves}
    return router


async def _agent_backend(settings, llm, model: str = "claude-a", *, opt_in: bool = True):  # type: ignore[no-untyped-def]
    from pincer.config.pricing import load_price_table
    from pincer.llm.cost_tracker import CostTracker
    from pincer.mcp.config import MCPConfig, MCPSamplingConfig, MCPServerConfig, MCPServerExportConfig, MCPTransport

    prices = load_price_table()
    costs = CostTracker(settings.db_path, settings.daily_budget_usd, prices)
    await costs.initialize()
    config = MCPConfig(
        servers=[MCPServerConfig(name="x", transport=MCPTransport.STDIO, command="x", sampling=opt_in)],
        server=MCPServerExportConfig(sampling=MCPSamplingConfig(enabled=True, model=model)),
    )
    return build_agent_backend(config, llm, costs, settings)


_HI = [{"role": "user", "content": {"type": "text", "text": "hi"}}]
_COST = (1_000 * 1 + 5 * 2) / 1_000_000  # the fixture rates


async def test_the_agent_backend_answers_through_the_router_and_records_the_call(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    """Sent with the pinned settings of an internal call, not the operator's."""
    settings = _settings(tmp_path, reasoning_effort="high", thinking="adaptive")
    leaf = _Leaf("anthropic", "claude-b")
    backend = await _agent_backend(settings, _router(monkeypatch, settings, leaf))

    reply = await backend.complete(_HI, max_tokens=50, system="Be brief.")

    assert reply == SamplingReply(
        "sampled", model="claude-a-snapshot", stop_reason="endTurn", cost_usd=pytest.approx(_COST)
    )
    [call] = leaf.calls
    assert call["messages"] == [LLMMessage(role=MessageRole.USER, content="hi")]
    assert (call["model"], call["max_tokens"], call["system"]) == ("claude-a", 50, "Be brief.")
    assert (call["reasoning_effort"], call["thinking"], call["pinned"]) == ("low", "disabled", True)
    assert await _stored(settings) == [("claude-a", pytest.approx(_COST))]


async def test_with_the_budget_reached_the_agent_backend_sends_nothing(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    settings = _settings(tmp_path, budget=_COST / 2)
    leaf = _Leaf("anthropic", "claude-a")
    handler = SamplingHandler(
        llm_backend=await _agent_backend(settings, _router(monkeypatch, settings, leaf)), enabled=True
    )

    assert await _answer(handler, _HI) == "sampled"
    assert await _answer(handler, _HI) == "[Sampling: daily budget reached]"
    assert len(leaf.calls) == 1


async def test_after_a_failover_the_provider_that_answered_is_priced(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    settings = _settings(tmp_path, openai_api_key="sk-test", openai_model="gpt-4o", fallback_providers=["openai"])
    router = _router(monkeypatch, settings, _Leaf("anthropic", "claude-a", fails=True), _Leaf("openai", "gpt-4o"))
    # At another price than gpt-4o, so pricing the model asked for would show
    backend = await _agent_backend(settings, router, model="test-fixture-model")

    reply = await backend.complete(_HI)

    assert (reply.model, reply.cost_usd) == ("gpt-4o-snapshot", pytest.approx(_COST))
    assert await _stored(settings) == [("gpt-4o", pytest.approx(_COST))]


async def test_a_reply_from_an_unpriced_failover_is_kept_and_its_cost_estimated(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    settings = _settings(tmp_path, openai_api_key="sk-test", openai_model="gpt-4o", fallback_providers=["openai"])
    router = _router(monkeypatch, settings, _Leaf("anthropic", "claude-a", fails=True), _Leaf("openai", "unpriced"))
    handler = SamplingHandler(llm_backend=await _agent_backend(settings, router), enabled=True, budget_per_day=1.0)

    assert (await handler.sample(_HI)).cost_usd is None
    assert handler.budget_remaining < 1.0


async def test_a_claude_model_on_an_openai_provider_becomes_its_own_model(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    """The default sampling model is a claude id, which OpenAI would reject."""
    settings = _settings(
        tmp_path, anthropic_api_key="", openai_api_key="sk-test", openai_model="gpt-4o", default_provider="openai"
    )
    leaf = _Leaf("openai", "gpt-4o", stop="stop")
    backend = await _agent_backend(settings, _router(monkeypatch, settings, leaf))

    reply = await backend.complete(_HI, model="claude-a")

    assert [c["model"] for c in leaf.calls] == ["gpt-4o"]
    assert reply.stop_reason == "endTurn"  # OpenAI's "stop", as MCP names it


@pytest.mark.parametrize(
    ("provider", "model", "sent"),
    [
        ("anthropic", "", "claude-sonnet-5-5"),
        ("anthropic", "claude-a", "claude-a"),
        ("kimi", "", "kimi-k2"),  # an Anthropic-compatible endpoint may serve no Claude model
        ("kimi", "claude-a", "claude-a"),  # set by the operator: a proxy can serve it
    ],
)
def test_the_model_the_agent_samples_with(tmp_path, provider, model, sent):  # type: ignore[no-untyped-def]
    from pincer.mcp.sampling import agent_sampling_model

    settings = _settings(
        tmp_path,
        default_provider=provider,
        anthropic_compatible_provider="kimi",
        anthropic_compatible_base_url="https://kimi.example/v1",
        anthropic_compatible_model="kimi-k2",
    )
    assert agent_sampling_model(settings, model) == sent


async def test_a_free_provider_samples_an_unpriced_model_at_no_cost(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    settings = _settings(
        tmp_path,
        default_provider="ollama",
        openai_compatible_provider="ollama",
        openai_compatible_base_url="http://localhost:11434/v1",
        openai_compatible_model="llama3.2",
    )
    leaf = _Leaf("ollama", "llama3.2")
    backend = await _agent_backend(settings, _router(monkeypatch, settings, leaf))

    assert (await backend.complete(_HI)).cost_usd == 0.0
    assert [c["model"] for c in leaf.calls] == ["llama3.2"]
    assert await _stored(settings) == [("llama3.2", 0.0)]


async def test_the_agent_backend_replaces_an_unpriced_requested_model(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    settings = _settings(tmp_path)
    leaf = _Leaf("anthropic", "claude-b")
    backend = await _agent_backend(settings, _router(monkeypatch, settings, leaf))

    await backend.complete(_HI, model="claude-unpriced")

    assert [c["model"] for c in leaf.calls] == ["claude-a"]


async def test_with_an_unpriced_sampling_model_the_agent_refuses_every_request(tmp_path, monkeypatch, caplog):  # type: ignore[no-untyped-def]
    settings = _settings(tmp_path)
    leaf = _Leaf("anthropic", "claude-a")
    backend = await _agent_backend(settings, _router(monkeypatch, settings, leaf), model="claude-unpriced")
    handler = SamplingHandler(llm_backend=backend, enabled=True)

    for _ in range(2):
        assert "no [pricing] entry for the sampling model 'claude-unpriced'" in await _answer(handler, _HI)
    assert leaf.calls == []
    assert len(_errors(caplog)) == 1


async def test_with_no_server_opted_in_an_unpriced_sampling_model_is_no_error(tmp_path, monkeypatch, caplog):  # type: ignore[no-untyped-def]
    """No server can send a request, so there is none to refuse (PR #532 review)."""
    settings = _settings(tmp_path)
    router = _router(monkeypatch, settings, _Leaf("anthropic", "claude-a"))

    assert await _agent_backend(settings, router, model="claude-unpriced", opt_in=False) is None
    assert _errors(caplog) == []


async def test_a_reply_cut_off_before_any_text_is_an_error_and_is_charged(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    """A reasoning model can spend the whole limit on reasoning: billed, with nothing to return."""
    settings = _settings(tmp_path)
    router = _router(monkeypatch, settings, _Leaf("anthropic", "claude-a", text="", stop="max_tokens"))
    handler = SamplingHandler(llm_backend=await _agent_backend(settings, router), enabled=True, budget_per_day=1.0)

    with pytest.raises(SamplingFailedError, match=r"max_tokens \(50\) was used up"):
        await handler.sample(_HI, max_tokens=50)

    assert handler.budget_remaining == pytest.approx(1.0 - _COST)


class _SlowLeaf(_Leaf):
    """Answers once `release` is set; `started` says the request is out."""

    def __init__(self) -> None:
        super().__init__("anthropic", "claude-a")
        self.started, self.release = asyncio.Event(), asyncio.Event()

    async def complete(self, messages, tools=None, model=None, **kwargs):  # type: ignore[no-untyped-def, override]
        self.started.set()
        await self.release.wait()
        return await super().complete(messages, tools, model, **kwargs)


async def _dropped_request(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    """A handler whose one request was cancelled by the server while the LLM was answering."""
    settings = _settings(tmp_path)
    leaf = _SlowLeaf()
    backend = await _agent_backend(settings, _router(monkeypatch, settings, leaf))
    handler = SamplingHandler(llm_backend=backend, enabled=True, budget_per_day=1.0)
    request = asyncio.create_task(handler.sample(_HI))
    await asyncio.wait_for(leaf.started.wait(), timeout=5)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    return settings, leaf, handler


async def test_a_request_the_server_dropped_is_still_charged(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    settings, leaf, handler = await _dropped_request(tmp_path, monkeypatch)
    following = asyncio.create_task(handler.sample(_HI))
    await asyncio.sleep(0.05)
    assert not following.done()  # it waits until the dropped one is charged
    assert leaf.calls == []

    leaf.release.set()
    await following

    assert handler.budget_remaining == pytest.approx(1.0 - 2 * _COST)
    assert await _stored(settings) == [("claude-a", pytest.approx(2 * _COST))]


async def test_a_request_cancelled_while_waiting_its_turn_is_never_sent(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    _, leaf, handler = await _dropped_request(tmp_path, monkeypatch)
    waiting = asyncio.create_task(handler.sample(_HI))
    await asyncio.sleep(0)
    waiting.cancel()
    leaf.release.set()
    await handler.drain()

    assert waiting.cancelled()
    assert len(leaf.calls) == 1


async def test_drain_charges_a_request_that_finishes_and_drops_one_that_does_not(tmp_path, monkeypatch, caplog):  # type: ignore[no-untyped-def]
    _, leaf, handler = await _dropped_request(tmp_path, monkeypatch)
    asyncio.get_running_loop().call_later(0.02, leaf.release.set)
    await handler.drain(timeout=5)
    assert handler.budget_remaining == pytest.approx(1.0 - _COST)
    assert "still running at shutdown" not in caplog.text

    _, _, stuck = await _dropped_request(tmp_path, monkeypatch)
    await stuck.drain(timeout=0.01)
    assert "still running at shutdown" in caplog.text


# ── the daily budget and the cost log (issue #357, PR #366 review) ───────────


def _settings(tmp_path, budget: float = 0.0, **overrides):  # type: ignore[no-untyped-def]
    """Explicit settings (no developer .env): one Anthropic key, the cost log in tmp_path."""
    from pincer.config import Settings

    base = {
        "telegram_bot_token": "123456:TEST",
        "anthropic_api_key": "sk-ant-test",
        "data_dir": tmp_path,
        "daily_budget_usd": budget,
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


def _shell(model: str = "test-fixture-model"):  # type: ignore[no-untyped-def]
    from pincer.mcp.config import MCPConfig, MCPSamplingConfig, MCPServerExportConfig
    from pincer.mcp.standalone import StandaloneMCPShell

    sampling = MCPSamplingConfig(enabled=True, model=model)
    return StandaloneMCPShell(mcp_config=MCPConfig(server=MCPServerExportConfig(enabled=True, sampling=sampling)))


class _Anthropic:
    """The Anthropic API as the real SDK sees it: every request recorded, each answered
    with one streamed text reply of 1,000 input tokens."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.clients: list = []

    def client(self, **kwargs):  # type: ignore[no-untyped-def]
        import httpx2
        from anthropic import AsyncAnthropic

        client = AsyncAnthropic(
            api_key=kwargs.get("api_key"), http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(self._handle))
        )
        self.clients.append(client)
        return client

    def _handle(self, request):  # type: ignore[no-untyped-def]
        import json

        import httpx2
        from anthropic_sse import sse_body, text

        self.requests.append(json.loads(request.content))
        body = sse_body([text("sampled")], "end_turn", usage={"input_tokens": 1_000})
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body)


@pytest.fixture
def anthropic_api(monkeypatch):  # type: ignore[no-untyped-def]
    api = _Anthropic()
    monkeypatch.setattr("pincer.llm.anthropic_common.AsyncAnthropic", api.client)
    return api


@pytest.fixture
def use_settings(monkeypatch):  # type: ignore[no-untyped-def]
    def use(settings):  # type: ignore[no-untyped-def]
        monkeypatch.setattr("pincer.config.get_settings_relaxed", lambda: settings)
        return settings

    return use


async def _sample(shell, model: str | None = None, messages: list | None = None) -> str:  # type: ignore[no-untyped-def]
    backend = await shell._build_llm_backend()
    handler = SamplingHandler(llm_backend=backend, enabled=True)
    return await _answer(handler, messages or [{"role": "user", "content": "hi"}], model=model)


async def _stored(settings) -> list[tuple[str, float]]:  # type: ignore[no-untyped-def]
    from pincer.config.pricing import load_price_table
    from pincer.llm.cost_tracker import CostTracker

    tracker = CostTracker(settings.db_path, prices=load_price_table())
    await tracker.initialize()
    rows = await tracker.get_costs_by_model("2000-01-01", "2100-01-01")
    return [(r["model"], r["total"]) for r in rows]


async def test_a_standalone_sampling_request_is_recorded(tmp_path, anthropic_api, use_settings):  # type: ignore[no-untyped-def]
    """Through the shell's own backend: the provider's usage, priced and stored (5 output tokens from
    the stream). Sent with the pinned effort and thinking of an internal call, not the operator's."""
    settings = use_settings(_settings(tmp_path, reasoning_effort="high", thinking="adaptive"))

    reply = await _sample(_shell("claude-opus-4-7"))

    assert reply == "sampled"
    assert [(r["model"], r.get("output_config"), r.get("thinking")) for r in anthropic_api.requests] == [
        ("claude-opus-4-7", {"effort": "low"}, None)
    ]
    assert await _stored(settings) == [("claude-opus-4-7", pytest.approx((1_000 * 1 + 5 * 2) / 1_000_000))]


async def test_with_the_budget_reached_standalone_sampling_sends_nothing(tmp_path, anthropic_api, use_settings):  # type: ignore[no-untyped-def]
    from pincer.config.pricing import TokenUsage, load_price_table
    from pincer.llm.cost_tracker import CostTracker

    settings = use_settings(_settings(tmp_path, budget=0.007))
    seed = CostTracker(settings.db_path, prices=load_price_table())
    await seed.initialize()
    await seed.record("anthropic", "test-fixture-model", TokenUsage(input_tokens=1_000))

    reply = await _sample(_shell())

    assert reply == "[Sampling: daily budget reached]"
    assert anthropic_api.requests == []


async def test_without_an_anthropic_key_sampling_has_no_backend(tmp_path, anthropic_api, use_settings, caplog):  # type: ignore[no-untyped-def]
    from pincer.config.main import _RelaxedSettings

    use_settings(_RelaxedSettings(_env_file=None, data_dir=tmp_path, anthropic_api_key=""))  # type: ignore[call-arg]

    reply = await _sample(_shell())

    assert reply == "[Sampling: no LLM backend configured]"
    assert anthropic_api.requests == []
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [
        "MCP sampling is enabled but has no Anthropic API key (PINCER_ANTHROPIC_API_KEY)"
    ]


_UNCHECKED = "[Sampling: could not check the daily budget, request not sent]"
_SETUP_FAILED = "MCP sampling: the daily budget can't be checked; every sampling request will be refused"


async def _sample_twice(shell) -> list[str]:  # type: ignore[no-untyped-def]
    """Two requests to one backend, built once as `run()` builds it."""
    handler = SamplingHandler(llm_backend=await shell._build_llm_backend(), enabled=True)
    return [await _answer(handler, [{"role": "user", "content": "hi"}]) for _ in range(2)]


def _errors(caplog) -> list[str]:  # type: ignore[no-untyped-def]
    return [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]


async def test_when_the_cost_log_cannot_be_opened_every_sampling_request_is_refused(
    tmp_path, anthropic_api, use_settings, caplog
):  # type: ignore[no-untyped-def]
    """Startup survives, the setup is not retried per request (one ERROR), nothing is sent."""
    (tmp_path / "not-a-dir").write_text("", encoding="utf-8")
    use_settings(_settings(tmp_path / "not-a-dir" / "data"))

    replies = await _sample_twice(_shell())

    assert replies == [_UNCHECKED, _UNCHECKED]
    assert anthropic_api.requests == []
    assert _errors(caplog) == [_SETUP_FAILED]


async def test_with_an_invalid_price_table_every_sampling_request_is_refused(
    tmp_path, anthropic_api, use_settings, caplog, monkeypatch
):  # type: ignore[no-untyped-def]
    """A PricingError no longer escapes `_build_llm_backend`, which would stop the whole server."""
    config = tmp_path / "config"
    config.mkdir()
    (config / "pincer.toml").write_text('[pricing."test-fixture-model"]\ninput = 1.0\n', encoding="utf-8")
    monkeypatch.setattr("pincer.config.pricing._config_dir", lambda: config)
    use_settings(_settings(tmp_path))

    replies = await _sample_twice(_shell())

    assert replies == [_UNCHECKED, _UNCHECKED]
    assert anthropic_api.requests == []
    assert _errors(caplog) == [_SETUP_FAILED]


async def test_when_the_budget_cannot_be_read_a_sampling_request_is_refused(
    tmp_path, anthropic_api, use_settings, monkeypatch
):  # type: ignore[no-untyped-def]
    """The cost database fails after a good startup: refused cleanly, nothing sent."""
    from sqlalchemy.exc import OperationalError

    async def unreadable(self):  # type: ignore[no-untyped-def]
        raise OperationalError("SELECT", {}, Exception("database is locked"))

    use_settings(_settings(tmp_path, budget=1.0))
    shell = _shell()
    backend = await shell._build_llm_backend()
    monkeypatch.setattr("pincer.services.costs.CostService.budget_reached", unreadable)

    reply = await _answer(SamplingHandler(llm_backend=backend, enabled=True), [{"role": "user", "content": "hi"}])

    assert reply == _UNCHECKED
    assert anthropic_api.requests == []


async def test_a_client_asking_for_an_unpriced_model_gets_the_configured_one(
    tmp_path, anthropic_api, use_settings, caplog
):  # type: ignore[no-untyped-def]
    """An unpriced call would be billed but never counted against the daily budget."""
    import logging

    settings = use_settings(_settings(tmp_path))

    with caplog.at_level(logging.INFO, logger="pincer.mcp.sampling"):
        reply = await _sample(_shell("test-fixture-model"), model="claude-unpriced")

    assert reply == "sampled"
    assert [r["model"] for r in anthropic_api.requests] == ["test-fixture-model"]
    assert [model for model, _ in await _stored(settings)] == ["test-fixture-model"]
    assert (
        "MCP sampling: no [pricing] entry for the requested model 'claude-unpriced'; using 'test-fixture-model'"
        in caplog.messages
    )


async def test_a_standalone_reply_names_the_answering_model_and_carries_the_system_prompt(
    tmp_path, anthropic_api, use_settings
):  # type: ignore[no-untyped-def]
    """The API's system prompt, not a user turn. The reply names the model the API reports (the
    fake stream says "claude-x"), the stop reason in MCP's terms, and the cost the log recorded,
    priced from the input as well as the output."""
    settings = use_settings(_settings(tmp_path))
    backend = await _shell("test-fixture-model")._build_llm_backend()

    reply = await backend.complete([{"role": "user", "content": "hi"}], model="claude-unpriced", system="Be brief.")

    [(_, recorded)] = await _stored(settings)
    assert recorded > 0
    assert reply == SamplingReply("sampled", model="claude-x", stop_reason="endTurn", cost_usd=pytest.approx(recorded))
    [request] = anthropic_api.requests
    assert request["model"] == "test-fixture-model"
    assert "Be brief." in str(request["system"])
    assert [m["role"] for m in request["messages"]] == ["user"]


async def test_a_client_asking_for_a_priced_model_gets_it(tmp_path, anthropic_api, use_settings):  # type: ignore[no-untyped-def]
    settings = use_settings(_settings(tmp_path))

    reply = await _sample(_shell("test-fixture-model"), model="claude-opus-4-7")

    assert reply == "sampled"
    assert [r["model"] for r in anthropic_api.requests] == ["claude-opus-4-7"]
    assert [model for model, _ in await _stored(settings)] == ["claude-opus-4-7"]


async def test_with_an_unpriced_configured_model_every_sampling_request_is_refused(
    tmp_path, anthropic_api, use_settings, caplog
):  # type: ignore[no-untyped-def]
    use_settings(_settings(tmp_path))

    replies = await _sample_twice(_shell("claude-unpriced"))

    unpriced = (
        "[Sampling: no [pricing] entry for the sampling model 'claude-unpriced' in pincer.toml / pincer.local.toml, "
        "request not sent]"
    )
    assert replies == [unpriced, unpriced]
    assert anthropic_api.requests == []
    assert _errors(caplog) == [
        "MCP sampling: no [pricing] entry for the sampling model 'claude-unpriced'; "
        "every sampling request will be refused"
    ]


# ── non-text sampling content (PR #366 review, round 3) ──────────────────────

_PNG = "iVBORw0KGgo="  # base64; the bytes are never decoded on the way to the API


async def test_an_image_in_a_sampling_message_is_sent_as_an_image(tmp_path, anthropic_api, use_settings):  # type: ignore[no-untyped-def]
    """MCP's {type, data, mimeType} becomes the API's base64 image block; images go before the
    text, as the provider always sends them."""
    use_settings(_settings(tmp_path))
    content = [{"type": "text", "text": "what is this?"}, {"type": "image", "data": _PNG, "mimeType": "image/png"}]

    reply = await _sample(_shell(), messages=[{"role": "user", "content": content}])

    assert reply == "sampled"
    assert [r["messages"] for r in anthropic_api.requests] == [
        [
            {
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _PNG}},
                    {"type": "text", "text": "what is this?"},
                ],
            }
        ]
    ]


@pytest.mark.parametrize(
    ("message", "reply"),
    [
        (
            {"role": "user", "content": {"type": "audio", "data": "UklGRg==", "mimeType": "audio/wav"}},
            "[Sampling: audio content is not supported, request not sent]",
        ),
        (
            {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "x", "input": {}}]},
            "[Sampling: tool_use content is not supported, request not sent]",
        ),
        (
            {"role": "user", "content": [{"type": "tool_result", "toolUseId": "t1", "content": []}]},
            "[Sampling: tool_result content is not supported, request not sent]",
        ),
        (
            {"role": "assistant", "content": {"type": "image", "data": _PNG, "mimeType": "image/png"}},
            "[Sampling: images are only supported in user messages, request not sent]",
        ),
    ],
    ids=["audio", "tool_use", "tool_result", "assistant-image"],
)
async def test_content_the_provider_cannot_take_is_refused_before_sending(
    tmp_path, anthropic_api, use_settings, caplog, message, reply
):  # type: ignore[no-untyped-def]
    """The Anthropic API takes no audio; sampling sends no tools; it takes images in user turns only."""
    use_settings(_settings(tmp_path))

    assert await _sample(_shell(), messages=[{"role": "user", "content": "hi"}, message]) == reply
    assert anthropic_api.requests == []
    assert _errors(caplog) == []


async def test_an_image_type_the_api_cannot_take_is_refused(tmp_path, anthropic_api, use_settings):  # type: ignore[no-untyped-def]
    use_settings(_settings(tmp_path))
    message = {"role": "user", "content": {"type": "image", "data": "Qk0=", "mimeType": "image/bmp"}}

    assert await _sample(_shell(), messages=[message]) == (
        "[Sampling: image/bmp images are not supported (use image/jpeg, image/png, image/gif or image/webp), "
        "request not sent]"
    )
    assert anthropic_api.requests == []


async def test_shutting_the_standalone_server_down_closes_the_sampling_client(tmp_path, anthropic_api, use_settings):  # type: ignore[no-untyped-def]
    """`run()` served and was stopped (the lifecycle pattern of test_mcp_standalone)."""
    from unittest.mock import patch

    use_settings(_settings(tmp_path))
    shell = _shell()
    stop = MagicMock(wait=AsyncMock(side_effect=asyncio.CancelledError))

    with (
        patch("pincer.mcp.core.PincerMCPServer", return_value=AsyncMock()),
        patch("asyncio.Event", return_value=stop),
        patch.object(shell, "_register_standalone_tools"),
    ):
        await shell.run()

    assert len(anthropic_api.clients) == 1
    assert anthropic_api.clients[0].is_closed()


async def test_a_failing_client_close_still_closes_the_cost_tracker_and_does_not_raise(tmp_path, caplog):  # type: ignore[no-untyped-def]
    """A raise here would replace the CancelledError (or the original error) in `run()`'s finally."""
    from pincer.config.pricing import load_price_table
    from pincer.llm.base import BaseLLMProvider
    from pincer.llm.cost_tracker import CostTracker
    from pincer.mcp.sampling import StandaloneLLMBackend

    class _TransportClosed(BaseLLMProvider):
        async def complete(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            raise NotImplementedError

        async def close(self) -> None:
            raise RuntimeError("transport closed")

    tracker = CostTracker(tmp_path / "test.db", prices=load_price_table())
    await tracker.initialize()
    backend = StandaloneLLMBackend(_TransportClosed(), tracker, "test-fixture-model", load_price_table())

    await backend.close()

    assert [(r.levelname, r.getMessage(), r.exc_info is not None) for r in caplog.records] == [
        ("WARNING", "MCP sampling: closing the Anthropic client failed", True)
    ]
    with pytest.raises(RuntimeError, match="CostTracker not initialized"):
        _ = tracker.service  # closed: the service is gone


def test_sampling_defaults_to_a_shipped_model() -> None:
    """The retired claude-sonnet-4 default had no price, so its spend could never be recorded."""
    from pincer.config.pricing import load_price_table
    from pincer.mcp.config import DEFAULT_SAMPLING_MODEL, MCPSamplingConfig

    assert MCPSamplingConfig().model == ""  # none set
    assert DEFAULT_SAMPLING_MODEL == "claude-sonnet-5-5"
    repo_root = __import__("pathlib").Path(__file__).resolve().parents[1]
    assert "claude-sonnet-5-5" in load_price_table(repo_root)
