"""Tests for CLI commands using typer.testing.CliRunner."""

from pathlib import Path

import pytest
from pydantic import SecretStr
from typer.testing import CliRunner

from pincer.cli import app


@pytest.fixture(autouse=True)
def _no_price_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests run `run` / `chat` on MagicMock settings, which name no real model to price;
    the price check has its own tests (test_pricing_entry_points)."""
    monkeypatch.setattr("pincer.cli.run.refuse_unpriced_models", lambda settings: None)
    monkeypatch.setattr("pincer.cli.chat.refuse_unpriced_models", lambda settings, **_: None)


runner = CliRunner()


def test_help_exits_zero() -> None:
    """--help exits 0 and output contains 'Pincer'."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "Pincer" in result.output


def test_config_no_crash() -> None:
    """config command doesn't crash (may show error about missing keys)."""
    result = runner.invoke(app, ["config"])
    # Should not raise; may exit 0 or show config
    assert result.exit_code in (0, 1)
    assert "Configuration" in result.output or "Error" in result.output or "Provider" in result.output


def test_config_shows_error_on_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    """config command prints [red]Error[/red] and doesn't crash when settings fail to load."""

    def _raise() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("pincer.config.get_settings", _raise)

    result = runner.invoke(app, ["config"])

    assert result.exit_code == 0
    assert "Error: boom" in result.output


def test_doctor_json_output() -> None:
    """doctor --json prints machine-readable JSON instead of the table.

    Not parsed strictly as JSON: rich's Console wraps long lines at the
    terminal width, which can break mid-string and produce invalid JSON in
    the captured output even though the underlying dump is well-formed.
    """
    result = runner.invoke(app, ["doctor", "--json"])

    assert result.exit_code == 0
    assert '"score"' in result.output
    assert '"checks"' in result.output
    assert "Check" not in result.output  # table view's column header shouldn't appear


def test_cost_shows_table() -> None:
    """cost command runs (may error but doesn't crash)."""
    result = runner.invoke(app, ["cost"])
    # May error if DB not initialized, but should not crash
    assert "Today" in result.output or "Total" in result.output or "Error" in result.output


def test_doctor_runs() -> None:
    """doctor command runs (exit code 0 or shows config table)."""
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 0
    assert "Configuration" in result.output or "Check" in result.output


# ── patch-coverage: new lines from ms365-standalone-mcp branch ───────────────


def test_run_calls_setup_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    """run() calls _setup_logging with the configured log level."""

    logged: list[str] = []
    monkeypatch.setattr("pincer.cli.run._setup_logging", lambda level: logged.append(level))

    async def _noop(settings):  # type: ignore[no-untyped-def]
        pass

    monkeypatch.setattr("pincer.cli.run._run_agent", _noop)

    runner.invoke(app, ["run"])

    assert logged, "_setup_logging was not called by run()"


def test_run_exits_on_settings_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """run() prints a clear error and exits 1 when settings fail to load."""

    def _raise() -> None:
        raise RuntimeError("bad config")

    monkeypatch.setattr("pincer.config.get_settings", _raise)

    result = runner.invoke(app, ["run"])

    assert result.exit_code == 1
    assert "Configuration error" in result.output
    assert "bad config" in result.output


def _mock_settings_with_telemetry(monkeypatch: pytest.MonkeyPatch, data_dir: Path):  # type: ignore[no-untyped-def]
    from unittest.mock import AsyncMock, MagicMock

    mock_settings = MagicMock()
    mock_settings.data_dir = data_dir  # `run` looks there for a background Pincer to attach to
    mock_settings.log_level.value = "WARNING"
    mock_settings.telemetry_uptrace_dsn = SecretStr("https://tok@127.0.0.1:9?grpc=4317")
    mock_settings.telemetry_posthog_dsn = None
    mock_settings.daily_budget_usd = 5.0
    monkeypatch.setattr("pincer.config.get_settings", lambda: mock_settings)
    monkeypatch.setattr("pincer.cli.run._run_agent", AsyncMock())
    return mock_settings


def test_run_telemetry_import_error_warns(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """run() warns (but doesn't crash) when a telemetry DSN is set but pincer-telemetry isn't installed."""
    import sys

    _mock_settings_with_telemetry(monkeypatch, tmp_path)
    monkeypatch.setitem(sys.modules, "pincer_telemetry", None)

    result = runner.invoke(app, ["run"])

    assert result.exit_code == 0
    assert "pincer-telemetry is not installed" in result.output


def test_run_telemetry_enabled_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """run() prints 'Telemetry enabled' once pincer_telemetry.init succeeds."""
    from pincer_telemetry import UptraceProvider

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    settings = _mock_settings_with_telemetry(monkeypatch, tmp_path)
    monkeypatch.setattr("pincer_telemetry.init", lambda *args, **kwargs: calls.append((args, kwargs)))

    result = runner.invoke(app, ["run"])

    assert result.exit_code == 0
    assert "Telemetry enabled" in result.output
    [(args, kwargs)] = calls
    assert isinstance(args[0], UptraceProvider)
    assert kwargs["service_name"] == settings.agent_name
    assert set(kwargs) == {"service_name", "version"}


def test_run_telemetry_init_failure_is_nonfatal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """run() keeps going (and reports the error) if pincer_telemetry.init raises."""

    def _raise(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("telemetry boom")

    _mock_settings_with_telemetry(monkeypatch, tmp_path)
    monkeypatch.setattr("pincer_telemetry.init", _raise)

    result = runner.invoke(app, ["run"])

    assert result.exit_code == 0
    assert "Telemetry init failed" in result.output
    assert "telemetry boom" in result.output


def _mock_settings_for_run(monkeypatch: pytest.MonkeyPatch, *, task_broker_url: str) -> None:
    from unittest.mock import MagicMock

    mock_settings = MagicMock()
    mock_settings.log_level.value = "WARNING"
    mock_settings.telemetry_uptrace_dsn = None
    mock_settings.telemetry_posthog_dsn = None
    mock_settings.task_broker_url = task_broker_url
    monkeypatch.setattr("pincer.config.get_settings", lambda: mock_settings)


def test_run_tasks_requires_redis_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    """`pincer run tasks` exits 1 with a clear message when the task broker isn't Redis."""
    _mock_settings_for_run(monkeypatch, task_broker_url="memory://")

    result = runner.invoke(app, ["run", "tasks"])

    assert result.exit_code == 1
    assert "requires a Redis task broker" in result.output


def test_run_tasks_dispatches_to_run_tasks_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """`pincer run tasks` calls _run_tasks_worker (not _run_agent) once the broker is redis."""
    _mock_settings_for_run(monkeypatch, task_broker_url="redis://localhost:6379/0")

    called: list[object] = []

    async def _noop(settings):  # type: ignore[no-untyped-def]
        called.append(settings)

    monkeypatch.setattr("pincer.cli.run._run_tasks_worker", _noop)

    result = runner.invoke(app, ["run", "tasks"])

    assert called, "_run_tasks_worker was not called"
    assert result.exit_code == 0


def test_run_bad_component_rejected() -> None:
    """`pincer run <unknown>` is rejected by Typer's own choice validation."""
    result = runner.invoke(app, ["run", "badvalue"])
    assert result.exit_code == 2


@pytest.mark.asyncio
async def test_chat_loop_degrades_mcp_memory_backend(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """_chat_loop warns and closes MCPMemoryBackend when memory_backend='mcp'."""
    from unittest.mock import AsyncMock, MagicMock

    from pincer.memory.mcp import MCPMemoryBackend

    # Fake memory store that passes isinstance(obj, MCPMemoryBackend)
    fake_memory = AsyncMock()
    fake_memory.__class__ = MCPMemoryBackend

    # Minimal mock settings
    mock_settings = MagicMock()
    mock_settings.memory_enabled = True
    mock_settings.memory_backend = "mcp"
    mock_settings.default_provider.value = "anthropic"
    mock_settings.db_path = tmp_path / "test.db"
    mock_settings.daily_budget_usd = 100.0
    mock_settings.agent_name = "TestAgent"
    mock_settings.log_level.value = "WARNING"
    mock_settings.summary_threshold = None
    mock_settings.summary_provider = ""
    mock_settings.summary_model = "test-model"

    mock_session = AsyncMock()
    mock_cost = AsyncMock()
    mock_llm = AsyncMock()
    mock_llm.close = AsyncMock()
    mock_agent = MagicMock(cancel_compactions=AsyncMock())

    monkeypatch.setattr("pincer.config.get_settings", lambda: mock_settings)
    monkeypatch.setattr("pincer.cli.chat._create_memory_backend", lambda _s: fake_memory)
    mock_router = MagicMock()
    mock_router.get_llm.return_value = mock_llm
    mock_router.get_summarizer.return_value = (mock_llm, "test-model")

    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=mock_session))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=mock_cost))
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock(return_value=mock_router))
    monkeypatch.setattr("pincer.core.agent.Agent", MagicMock(return_value=mock_agent))

    # Exit the input loop immediately on first prompt
    import pincer.cli.chat as _cli_mod

    monkeypatch.setattr(_cli_mod.console, "input", lambda _p: (_ for _ in ()).throw(EOFError()))

    from pincer.cli.chat import _chat_loop

    await _chat_loop()

    # The MCPMemoryBackend degradation branch must have run
    fake_memory.close.assert_called_once()


@pytest.mark.asyncio
async def test_chat_loop_builds_the_compactor_with_a_non_mcp_memory_store(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """_chat_loop builds the history compactor with the memory store when it is not an MCPMemoryBackend."""
    from unittest.mock import AsyncMock, MagicMock

    from pincer.memory.sqlite import SQLiteMemoryBackend

    # Fake memory that is NOT MCPMemoryBackend → hits the else branch
    fake_memory = AsyncMock()
    fake_memory.__class__ = SQLiteMemoryBackend

    mock_settings = MagicMock()
    mock_settings.memory_enabled = True
    mock_settings.memory_backend = "sqlite"
    mock_settings.default_provider.value = "anthropic"
    mock_settings.db_path = tmp_path / "test.db"
    mock_settings.daily_budget_usd = 100.0
    mock_settings.agent_name = "TestAgent"
    mock_settings.log_level.value = "WARNING"
    mock_settings.summary_model = "test-model"
    mock_settings.summary_threshold = None
    mock_settings.summary_provider = ""
    mock_settings.summary_model = "test-model"

    mock_llm = AsyncMock()
    mock_llm.close = AsyncMock()

    summarizer_calls: list[bool] = []

    def _mock_summarizer(*args, **_kwargs):  # type: ignore[no-untyped-def]
        summarizer_calls.append(args[4])  # the memory store
        return MagicMock()

    monkeypatch.setattr("pincer.config.get_settings", lambda: mock_settings)
    monkeypatch.setattr("pincer.cli.chat._create_memory_backend", lambda _s: fake_memory)
    mock_router = MagicMock()
    mock_router.get_llm.return_value = mock_llm
    mock_router.get_summarizer.return_value = (mock_llm, "test-model")

    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock(return_value=mock_router))
    monkeypatch.setattr("pincer.core.compaction.Compactor", _mock_summarizer)
    monkeypatch.setattr("pincer.core.agent.Agent", MagicMock(return_value=MagicMock(cancel_compactions=AsyncMock())))

    import pincer.cli.chat as _cli_mod

    monkeypatch.setattr(_cli_mod.console, "input", lambda _p: (_ for _ in ()).throw(EOFError()))

    from pincer.cli.chat import _chat_loop

    await _chat_loop()

    assert summarizer_calls == [fake_memory], "the compactor saves summaries to the non-MCP memory store"


@pytest.mark.asyncio
async def test_chat_loop_gives_the_compactor_the_summary_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A set summary value is passed as is; an empty one as None, so the provider
    uses the global setting (issue #345)."""
    from unittest.mock import AsyncMock, MagicMock

    from pincer.memory.sqlite import SQLiteMemoryBackend

    fake_memory = AsyncMock()
    fake_memory.__class__ = SQLiteMemoryBackend

    mock_settings = MagicMock()
    mock_settings.memory_enabled = True
    mock_settings.memory_backend = "sqlite"
    mock_settings.default_provider.value = "anthropic"
    mock_settings.db_path = tmp_path / "test.db"
    mock_settings.daily_budget_usd = 100.0
    mock_settings.agent_name = "TestAgent"
    mock_settings.log_level.value = "WARNING"
    mock_settings.summary_threshold = None
    mock_settings.summary_provider = ""
    mock_settings.summary_model = "test-model"
    mock_settings.summary_reasoning_effort = "low"
    mock_settings.summary_thinking = ""

    mock_llm = AsyncMock()
    mock_llm.close = AsyncMock()
    built: list[dict] = []

    def _capture_summarizer(*_args, **kwargs):  # type: ignore[no-untyped-def]
        built.append(kwargs)
        return MagicMock()

    monkeypatch.setattr("pincer.config.get_settings", lambda: mock_settings)
    monkeypatch.setattr("pincer.cli.chat._create_memory_backend", lambda _s: fake_memory)
    mock_router = MagicMock()
    mock_router.get_llm.return_value = mock_llm
    mock_router.get_summarizer.return_value = (mock_llm, "test-model")
    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock(return_value=mock_router))
    monkeypatch.setattr("pincer.core.compaction.Compactor", _capture_summarizer)
    monkeypatch.setattr("pincer.core.agent.Agent", MagicMock(return_value=MagicMock(cancel_compactions=AsyncMock())))

    import pincer.cli.chat as _cli_mod

    monkeypatch.setattr(_cli_mod.console, "input", lambda _p: (_ for _ in ()).throw(EOFError()))

    from pincer.cli.chat import _chat_loop

    await _chat_loop()

    assert len(built) == 1, "the Compactor must be built"
    sent = {key: built[0].get(key, "<not passed>") for key in ("reasoning_effort", "thinking")}
    assert sent == {"reasoning_effort": "low", "thinking": None}


# ── patch-coverage: _build_core / _register_channel_bound_tools ─────────────


def _mock_settings_for_build_core(tmp_path: Path):
    from unittest.mock import MagicMock

    settings = MagicMock()
    settings.db_path = tmp_path / "test.db"
    settings.daily_budget_usd = 100.0
    settings.audit_disabled = True
    settings.rate_messages_per_min = 20
    settings.rate_tools_per_min = 20
    settings.max_concurrent_llm = 2
    settings.cache_backend_url = "memory://"
    settings.cache_prefix = "{environment}:{service}"
    settings.environment = "test"
    settings.memory_enabled = False
    settings.skills_dir = tmp_path / "skills"
    settings.skills_max_loaded_per_root = 50
    settings.skill_sandbox_disabled = False
    settings.skills_cache_dir = tmp_path / "skills-cache"
    settings.data_dir = tmp_path
    return settings


@pytest.mark.asyncio
async def test_build_core_refuses_an_unusable_remote_skills_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`pincer run` and `pincer run tasks` (both via _build_core) must not start with a
    remote skills root they can't use; the error names the storage settings."""
    from unittest.mock import AsyncMock, MagicMock

    import typer

    from pincer.cli.run import _build_core
    from pincer.exceptions import SkillLoadError

    settings = _mock_settings_for_build_core(tmp_path)
    settings.skills_dir = "s3://bucket/team"
    mock_router = MagicMock()
    mock_router.get_llm.return_value = AsyncMock()
    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.security.rate_limiter.get_rate_limiter", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock(return_value=mock_router))
    monkeypatch.setattr("pincer.tools.bootstrap.register_default_tools", MagicMock(return_value={}))
    monkeypatch.setattr("pincer.mcp.load_mcp_config", MagicMock(side_effect=RuntimeError("no config in test env")))
    monkeypatch.setattr(
        "pincer.services.skills.open_usable_skills_root",
        MagicMock(side_effect=SkillLoadError("Skills root s3://bucket/team is not usable. PINCER_STORAGE_S3_X")),
    )

    with pytest.raises(typer.Exit) as exc_info:
        await _build_core(settings)

    assert exc_info.value.exit_code == 1
    assert "PINCER_STORAGE_S3_X" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_build_core_returns_core_components(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """_build_core wires up the shared core and returns a CoreComponents with every field set."""
    from unittest.mock import AsyncMock, MagicMock

    from pincer.cli.run import CoreComponents, _build_core

    settings = _mock_settings_for_build_core(tmp_path)

    mock_llm = AsyncMock()
    mock_router = MagicMock()
    mock_router.get_llm.return_value = mock_llm
    mock_agent = MagicMock()

    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.security.rate_limiter.get_rate_limiter", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock(return_value=mock_router))
    monkeypatch.setattr("pincer.tools.bootstrap.register_default_tools", MagicMock(return_value={}))
    monkeypatch.setattr("pincer.core.agent.Agent", MagicMock(return_value=mock_agent))
    monkeypatch.setattr("pincer.mcp.load_mcp_config", MagicMock(side_effect=RuntimeError("no config in test env")))

    core = await _build_core(settings)

    assert isinstance(core, CoreComponents)
    assert core.agent is mock_agent
    assert core.llm is mock_llm
    assert core.memory_store is None
    assert core.mcp_manager is None


@pytest.mark.parametrize(
    ("fallbacks", "memory_tools", "selects"),
    [
        ([], None, False),  # Anthropic only, no memory server configured: every tool is sent, as before selection
        ([], [], False),  # configured but it failed to connect: nothing to rank on, every tool is sent
        ([], ["memory_store"], True),  # connected: the selector picks the turn's tools
        (["openai"], None, True),  # an OpenAI-wire provider is reachable: its 128-tool limit can bite
        (["openai"], [], True),
    ],
    ids=[
        "anthropic-only-no-server",
        "anthropic-only-server-down",
        "memory-server",
        "openai-fallback",
        "openai-server-down",
    ],
)
@pytest.mark.asyncio
async def test_build_core_selects_tools_only_where_it_can_rank_or_a_wire_caps_the_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fallbacks: list[str], memory_tools: list[str] | None, selects: bool
) -> None:
    """Without ranking a selector can only cut the registry at the cap in registry order: that is for a wire that
    rejects more tools, never for an Anthropic-only deployment, which keeps sending every tool. Whether the memory
    server is connected is asked per turn, so one that comes up later turns selection on."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from pincer.cli.run import _build_core
    from pincer.tools.selection import ToolSelector

    settings = _mock_settings_for_build_core(tmp_path)
    settings.tool_selection_enabled = True
    settings.tool_selection_max = 50
    settings.default_provider = "anthropic"
    settings.fallback_providers = fallbacks
    settings.openai_compatible_provider = ""
    settings.memory_mcp_server = "memory"
    mock_router = MagicMock()
    mock_router.get_llm.return_value = AsyncMock()
    mock_agent = MagicMock()
    mock_agent.tool_selector = None
    manager = MagicMock()
    manager.config = SimpleNamespace(servers=[SimpleNamespace(name="memory", enabled=True)])
    manager.start = AsyncMock(return_value={"memory": bool(memory_tools)})
    manager.total_tool_count.return_value = 3
    manager.tool_names.return_value = memory_tools or []
    manager.has_tool.return_value = bool(memory_tools)  # the tool index comes with the memory server's tools
    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.security.rate_limiter.get_rate_limiter", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock(return_value=mock_router))
    monkeypatch.setattr("pincer.tools.bootstrap.register_default_tools", MagicMock(return_value={}))
    monkeypatch.setattr("pincer.core.agent.Agent", MagicMock(return_value=mock_agent))
    if memory_tools is not None:
        monkeypatch.setattr("pincer.mcp.MCPClientManager", MagicMock(return_value=manager))
        monkeypatch.setattr(
            "pincer.mcp.load_mcp_config", MagicMock(return_value=SimpleNamespace(enabled=True, servers=[1]))
        )
    else:
        monkeypatch.setattr("pincer.mcp.load_mcp_config", MagicMock(side_effect=RuntimeError("no config in test env")))

    core = await _build_core(settings)

    selector = core.agent.tool_selector
    assert isinstance(selector, ToolSelector)  # precondition: selection is enabled
    schemas = [{"name": f"t{i}"} for i in range(60)]  # over the cap
    assert selector.applies(schemas) is selects
    if memory_tools == []:  # the server comes up later
        manager.tool_names.return_value = ["memory_store"]
        manager.has_tool.return_value = True
        assert selector.applies(schemas) is True


@pytest.mark.asyncio
async def test_build_core_meters_the_thread_manager_s_llm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The rolling thread summary is a request like any other: the thread manager `pincer run`
    installs refuses it at the budget, before the provider is asked (issue #357)."""
    from unittest.mock import AsyncMock, MagicMock

    from pincer.cli.run import _build_core
    from pincer.exceptions import DailyBudgetReachedError
    from pincer.llm.base import LLMMessage, MessageRole

    settings = _mock_settings_for_build_core(tmp_path)
    settings.voice_enabled = True
    settings.voice_outbound_enabled = False
    settings.twilio_account_sid = "AC_test"
    settings.receptionist_enabled = False
    settings.default_provider = "anthropic"

    provider = AsyncMock()
    mock_router = MagicMock()
    mock_router.get_llm.return_value = provider
    tracker = AsyncMock()
    tracker.budget_reached.return_value = True
    installed: list[object] = []

    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=tracker))
    monkeypatch.setattr("pincer.security.rate_limiter.get_rate_limiter", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock(return_value=mock_router))
    monkeypatch.setattr("pincer.tools.bootstrap.register_default_tools", MagicMock(return_value={}))
    monkeypatch.setattr("pincer.core.agent.Agent", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.mcp.load_mcp_config", MagicMock(side_effect=RuntimeError("no config in test env")))
    monkeypatch.setattr(
        "pincer.voice.threads.init_thread_manager", lambda settings, llm=None, memory=None: installed.append(llm)
    )
    monkeypatch.setattr("pincer.voice.threads.register_thread_tools", MagicMock())
    monkeypatch.setattr("pincer.voice.call_tools.register_call_tools", MagicMock())

    await _build_core(settings)

    [thread_llm] = installed  # precondition: the voice block ran and installed a thread manager
    with pytest.raises(DailyBudgetReachedError):
        await thread_llm.complete([LLMMessage(role=MessageRole.USER, content="merge")])  # type: ignore[attr-defined]
    provider.complete.assert_not_awaited()


@pytest.mark.parametrize("enabled", [True, False])
async def test_build_core_lets_a_connected_server_sample_through_the_agents_llm(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, enabled: bool
) -> None:
    """End to end over stdio: a server that opted in gets its answer from the agent's router,
    and with sampling off it is refused (issue #350)."""
    pytest.importorskip("mcp")
    from unittest.mock import AsyncMock, MagicMock

    from test_mcp_sampling_client import _config

    from pincer.cli.run import _build_core
    from pincer.config.pricing import load_price_table
    from pincer.llm.base import LLMResponse
    from pincer.llm.router import LLMRouter
    from pincer.mcp.config import MCPSamplingConfig

    settings = _mock_settings_for_build_core(tmp_path)
    settings.default_provider = "anthropic"
    settings.fallback_providers = []
    settings.openai_compatible_provider = settings.anthropic_compatible_provider = ""
    settings.tool_selection_enabled = False
    provider = AsyncMock()
    provider.complete.return_value = LLMResponse(
        content="42", model="claude-a", provider="anthropic", request_model="claude-a"
    )
    monkeypatch.setattr("pincer.llm.router.get_settings", lambda: settings)
    monkeypatch.setattr(LLMRouter, "_build_pool", lambda self: {"anthropic": provider})
    monkeypatch.setattr(LLMRouter, "get_summarizer", lambda self: (provider, "claude-a"))
    tracker = AsyncMock(prices=load_price_table())
    tracker.budget_reached.return_value = False
    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=tracker))
    monkeypatch.setattr("pincer.security.rate_limiter.get_rate_limiter", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.tools.bootstrap.register_default_tools", MagicMock(return_value={}))
    monkeypatch.setattr("pincer.core.agent.Agent", MagicMock(return_value=MagicMock()))
    config = _config(tmp_path, MCPSamplingConfig(enabled=enabled, model="claude-a"))
    monkeypatch.setattr("pincer.mcp.load_mcp_config", MagicMock(return_value=config))

    core = await _build_core(settings)
    assert core.mcp_manager is not None
    try:
        result = str(await core.tools.execute("sampler__ask", {"prompt": "hi"}))
    finally:
        await core.mcp_manager.stop()

    assert ("claude-a: 42" in result) is enabled
    # The SDK's own refusal: with sampling off the capability is not even advertised
    assert ("Sampling not supported" in result) is not enabled
    assert provider.complete.await_count == tracker.record.await_count == int(enabled)


@pytest.mark.asyncio
async def test_build_core_gives_the_compactor_the_summary_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A set summary value is passed as is; an empty one as None, so the provider
    uses the global setting (issue #345)."""
    from unittest.mock import AsyncMock, MagicMock

    from pincer.cli.run import _build_core

    settings = _mock_settings_for_build_core(tmp_path)
    settings.memory_enabled = True
    settings.summary_threshold = None
    settings.summary_provider = ""
    settings.summary_model = "test-model"
    settings.summary_reasoning_effort = "low"
    settings.summary_thinking = ""

    mock_router = MagicMock()
    mock_router.get_llm.return_value = AsyncMock()
    mock_router.get_summarizer.return_value = (AsyncMock(), "test-model")
    built: list[dict] = []

    def _capture_summarizer(*_args, **kwargs):  # type: ignore[no-untyped-def]
        built.append(kwargs)
        return MagicMock()

    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.security.rate_limiter.get_rate_limiter", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock(return_value=mock_router))
    monkeypatch.setattr("pincer.cli.run._create_memory_backend", lambda _s: AsyncMock())
    monkeypatch.setattr("pincer.core.compaction.Compactor", _capture_summarizer)
    monkeypatch.setattr("pincer.tools.bootstrap.register_default_tools", MagicMock(return_value={}))
    monkeypatch.setattr("pincer.core.agent.Agent", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.mcp.load_mcp_config", MagicMock(side_effect=RuntimeError("no config in test env")))

    await _build_core(settings)

    assert len(built) == 1, "the Compactor must be built"
    sent = {key: built[0].get(key, "<not passed>") for key in ("reasoning_effort", "thinking")}
    assert sent == {"reasoning_effort": "low", "thinking": None}


@pytest.mark.asyncio
async def test_build_core_passes_none_summary_settings_as_send_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`none` is passed as "" (send nothing), not None (the global setting) (issue #345)."""
    from unittest.mock import AsyncMock, MagicMock

    from pincer.cli.run import _build_core

    settings = _mock_settings_for_build_core(tmp_path)
    settings.memory_enabled = True
    settings.summary_threshold = None
    settings.summary_provider = ""
    settings.summary_model = "test-model"
    settings.summary_reasoning_effort = "default"
    settings.summary_thinking = "default"

    mock_router = MagicMock()
    mock_router.get_llm.return_value = AsyncMock()
    mock_router.get_summarizer.return_value = (AsyncMock(), "test-model")
    built: list[dict] = []

    def _capture_summarizer(*_args, **kwargs):  # type: ignore[no-untyped-def]
        built.append(kwargs)
        return MagicMock()

    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.security.rate_limiter.get_rate_limiter", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock(return_value=mock_router))
    monkeypatch.setattr("pincer.cli.run._create_memory_backend", lambda _s: AsyncMock())
    monkeypatch.setattr("pincer.core.compaction.Compactor", _capture_summarizer)
    monkeypatch.setattr("pincer.tools.bootstrap.register_default_tools", MagicMock(return_value={}))
    monkeypatch.setattr("pincer.core.agent.Agent", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.mcp.load_mcp_config", MagicMock(side_effect=RuntimeError("no config in test env")))

    await _build_core(settings)

    assert len(built) == 1, "the Compactor must be built"
    sent = {key: built[0].get(key, "<not passed>") for key in ("reasoning_effort", "thinking")}
    assert sent == {"reasoning_effort": "", "thinking": ""}


@pytest.mark.asyncio
async def test_build_core_enables_audit_logging(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from pincer.cli.run import _build_core

    settings = _mock_settings_for_build_core(tmp_path)
    settings.audit_disabled = False

    mock_router = MagicMock()
    mock_router.get_llm.return_value = AsyncMock()
    mock_audit_logger = MagicMock()

    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.security.rate_limiter.get_rate_limiter", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock(return_value=mock_router))
    monkeypatch.setattr("pincer.tools.bootstrap.register_default_tools", MagicMock(return_value={}))
    monkeypatch.setattr("pincer.core.agent.Agent", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.security.audit.get_audit_logger", AsyncMock(return_value=mock_audit_logger))
    monkeypatch.setattr("pincer.mcp.load_mcp_config", MagicMock(side_effect=RuntimeError("no config in test env")))

    core = await _build_core(settings)

    assert core.audit_logger is mock_audit_logger


def test_register_channel_bound_tools_send_file_and_send_image() -> None:
    """send_file/send_image close over channel_map and route through the right channel by name."""
    from unittest.mock import AsyncMock

    from pincer.cli.run import _register_channel_bound_tools
    from pincer.tools.registry import ToolRegistry

    tools = ToolRegistry()
    fake_channel = AsyncMock()
    channel_map = {"telegram": fake_channel}
    _register_channel_bound_tools(tools, channel_map)

    assert {"send_file", "send_image"} <= set(tools.list_tools())


@pytest.mark.asyncio
async def test_send_file_handler_errors_without_channel(tmp_path: Path) -> None:
    from pincer.cli.run import _register_channel_bound_tools
    from pincer.tools.registry import ToolRegistry

    tools = ToolRegistry()
    _register_channel_bound_tools(tools, {})

    result = await tools.execute("send_file", {"path": str(tmp_path / "missing.txt")}, context={})
    assert "Error" in result


@pytest.mark.asyncio
async def test_send_file_handler_errors_when_file_exists_but_no_active_channel(tmp_path: Path) -> None:
    from pincer.cli.run import _register_channel_bound_tools
    from pincer.tools.registry import ToolRegistry

    tools = ToolRegistry()
    _register_channel_bound_tools(tools, {})

    file_path = tmp_path / "report.csv"
    file_path.write_text("a,b,c\n")

    result = await tools.execute("send_file", {"path": str(file_path)}, context={})
    assert "No active channel" in result


@pytest.mark.asyncio
async def test_send_file_handler_sends_existing_file(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from pincer.cli.run import _register_channel_bound_tools
    from pincer.tools.registry import ToolRegistry

    tools = ToolRegistry()
    fake_channel = AsyncMock()
    channel_map = {"telegram": fake_channel}
    _register_channel_bound_tools(tools, channel_map)

    file_path = tmp_path / "report.csv"
    file_path.write_text("a,b,c\n")

    result = await tools.execute(
        "send_file",
        {"path": str(file_path), "caption": "here"},
        context={"user_id": "123", "channel": "telegram"},
    )

    fake_channel.send_file.assert_awaited_once_with("123", str(file_path), "here")
    assert "File sent" in result


@pytest.mark.asyncio
async def test_send_image_handler_errors_without_channel() -> None:
    from pincer.cli.run import _register_channel_bound_tools
    from pincer.tools.registry import ToolRegistry

    tools = ToolRegistry()
    _register_channel_bound_tools(tools, {})

    result = await tools.execute("send_image", {"url": "https://example.com/cat.png"}, context={})
    assert "Error" in result


@pytest.mark.asyncio
async def test_send_image_handler_sends_photo() -> None:
    from unittest.mock import AsyncMock

    from pincer.cli.run import _register_channel_bound_tools
    from pincer.tools.registry import ToolRegistry

    tools = ToolRegistry()
    fake_channel = AsyncMock()
    channel_map = {"telegram": fake_channel}
    _register_channel_bound_tools(tools, channel_map)

    result = await tools.execute(
        "send_image",
        {"url": "https://example.com/cat.png", "caption": "cute"},
        context={"user_id": "123", "channel": "telegram"},
    )

    fake_channel.send_photo.assert_awaited_once_with("123", "https://example.com/cat.png", "cute")
    assert "Image sent" in result


@pytest.mark.asyncio
async def test_send_image_handler_sends_gif_via_send_animation() -> None:
    from unittest.mock import AsyncMock

    from pincer.cli.run import _register_channel_bound_tools
    from pincer.tools.registry import ToolRegistry

    tools = ToolRegistry()
    fake_channel = AsyncMock()
    channel_map = {"telegram": fake_channel}
    _register_channel_bound_tools(tools, channel_map)

    result = await tools.execute(
        "send_image",
        {"url": "https://media.giphy.com/party.gif"},
        context={"user_id": "123", "channel": "telegram"},
    )

    fake_channel.send_animation.assert_awaited_once_with("123", "https://media.giphy.com/party.gif", "")
    assert "Image sent" in result


@pytest.mark.asyncio
async def test_send_image_handler_reports_error_on_send_failure() -> None:
    from unittest.mock import AsyncMock

    from pincer.cli.run import _register_channel_bound_tools
    from pincer.tools.registry import ToolRegistry

    tools = ToolRegistry()
    fake_channel = AsyncMock()
    fake_channel.send_photo.side_effect = RuntimeError("hotlink blocked")
    channel_map = {"telegram": fake_channel}
    _register_channel_bound_tools(tools, channel_map)

    result = await tools.execute(
        "send_image",
        {"url": "https://example.com/cat.png"},
        context={"user_id": "123", "channel": "telegram"},
    )

    assert "Error" in result
    assert "hotlink blocked" in result


@pytest.mark.asyncio
async def test_run_agent_wires_core_and_channel_bound_tools_before_channel_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_run_agent must build the core and register send_file/send_image before touching channels.

    Verifying the full startup/shutdown sequence end-to-end would mean mocking
    every subsystem it wires together (channel router, MCP, the repid task
    worker, signal handling) for little real assurance — instead this pins
    down the observable contract of its first few lines by forcing a
    controlled failure right after them.
    """
    from unittest.mock import AsyncMock, MagicMock

    from pincer.cli.run import CoreComponents, _run_agent

    mock_tools = MagicMock()
    core = CoreComponents(
        session_mgr=AsyncMock(),
        cost_tracker=AsyncMock(),
        audit_logger=None,
        rate_limiter=MagicMock(),
        llm_router=MagicMock(),
        llm=AsyncMock(),
        memory_store=None,
        tools=mock_tools,
        skill_service=MagicMock(),
        mcp_manager=None,
        agent=MagicMock(),
    )

    registered_with: list[tuple[object, dict]] = []

    def _fake_register(tools, channel_map):
        registered_with.append((tools, channel_map))
        raise RuntimeError("stop here — rest of _run_agent is out of scope for this test")

    order: list[str] = []
    prepare = AsyncMock(side_effect=lambda *_a, **_k: order.append("storage"))
    build = AsyncMock(side_effect=lambda *_a: order.append("core") or core)
    monkeypatch.setattr("pincer.cli.run._prepare_storage_or_exit", prepare)
    monkeypatch.setattr("pincer.cli.run._build_core", build)
    monkeypatch.setattr("pincer.cli.run._register_channel_bound_tools", _fake_register)

    settings = MagicMock()
    settings.skills_index_watch_interval_seconds = 0
    with pytest.raises(RuntimeError, match="stop here"):
        await _run_agent(settings)

    assert registered_with == [(mock_tools, {})]
    # The storage root is prepared (with the legacy migration) before anything reads skills.
    prepare.assert_awaited_once_with(settings, migrate=True)
    assert order == ["storage", "core"]


@pytest.mark.asyncio
@pytest.mark.parametrize("interval", [300, 0])
async def test_run_agent_starts_skill_index_watcher(monkeypatch: pytest.MonkeyPatch, interval: int) -> None:
    """`pincer run` applies `pincer skills rebuild` in the background (unless disabled)."""
    from unittest.mock import AsyncMock, MagicMock

    from pincer.cli.run import _run_agent

    core = MagicMock()
    watcher_cls = MagicMock()
    watcher_cls.return_value.start = AsyncMock()
    monkeypatch.setattr("pincer.cli.run._prepare_storage_or_exit", AsyncMock())
    monkeypatch.setattr("pincer.cli.run._build_core", AsyncMock(return_value=core))
    monkeypatch.setattr("pincer.services.skills.SkillIndexWatcher", watcher_cls)
    monkeypatch.setattr(
        "pincer.cli.run._register_channel_bound_tools", MagicMock(side_effect=RuntimeError("stop here"))
    )

    settings = MagicMock()
    settings.skills_index_watch_interval_seconds = interval
    with pytest.raises(RuntimeError, match="stop here"):
        await _run_agent(settings)

    if interval:
        watcher_cls.assert_called_once_with(core.skill_service, interval=300)
        watcher_cls.return_value.start.assert_awaited_once()
    else:
        watcher_cls.assert_not_called()


# ── patch-coverage: storage root wiring ──────────────────────────────────────


def test_run_banner_shows_the_storage_root_and_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    from pincer.config.main import _RelaxedSettings

    settings = _RelaxedSettings(data_dir=tmp_path / "data", storage_root="s3://acme/")  # type: ignore[call-arg]
    monkeypatch.setattr("pincer.config.get_settings", lambda: settings)
    monkeypatch.setattr("pincer.cli.run._run_agent", AsyncMock())

    result = runner.invoke(app, ["run"])

    assert "Storage root: s3://acme/" in result.output
    assert "Skills dir: s3://acme/skills" in result.output
    assert "Workspace: s3://acme/workspace" in result.output


@pytest.mark.asyncio
async def test_tasks_worker_prepares_storage_without_migrating(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker creates the folders before building its core, and leaves the one-time
    migration to the main process."""
    from unittest.mock import AsyncMock, MagicMock

    from pincer.cli.run import _run_tasks_worker

    prepare = AsyncMock()
    monkeypatch.setattr("pincer.cli.run._prepare_storage_or_exit", prepare)
    monkeypatch.setattr("pincer.cli.run._build_core", AsyncMock(side_effect=RuntimeError("stop here")))

    settings = MagicMock()
    with pytest.raises(RuntimeError, match="stop here"):
        await _run_tasks_worker(settings)

    prepare.assert_awaited_once_with(settings, migrate=False)


@pytest.mark.asyncio
async def test_build_core_gives_mcp_the_workspace_uploads(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """MCP servers get the workspace's uploads/ folder and a hook that refreshes it from the bucket."""
    from unittest.mock import AsyncMock, MagicMock

    from pincer.cli.run import _build_core

    settings = _mock_settings_for_build_core(tmp_path)
    mock_router = MagicMock()
    mock_router.get_llm.return_value = AsyncMock()
    mcp_cfg = MagicMock(enabled=True, servers={"ocr": MagicMock()})
    mcp_cfg.server.sampling.enabled = False
    manager = MagicMock(start=AsyncMock(return_value={"ocr": True}), total_tool_count=MagicMock(return_value=1))
    manager_cls = MagicMock(return_value=manager)
    fetch = MagicMock()

    monkeypatch.setattr("pincer.core.session.SessionManager", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.llm.cost_tracker.CostTracker", MagicMock(return_value=AsyncMock()))
    monkeypatch.setattr("pincer.security.rate_limiter.get_rate_limiter", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.llm.router.LLMRouter", MagicMock(return_value=mock_router))
    monkeypatch.setattr("pincer.tools.bootstrap.register_default_tools", MagicMock(return_value={}))
    monkeypatch.setattr("pincer.core.agent.Agent", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("pincer.mcp.load_mcp_config", MagicMock(return_value=mcp_cfg))
    monkeypatch.setattr("pincer.mcp.MCPClientManager", manager_cls)
    monkeypatch.setattr("pincer.cli.run._workspace_local", lambda _s: tmp_path / "ws")
    monkeypatch.setattr("pincer.cli.run._workspace_fetch", lambda _s: fetch)

    core = await _build_core(settings)

    assert core.mcp_manager is manager
    kwargs = manager_cls.call_args.kwargs
    assert kwargs["local_upload_root"] == tmp_path / "ws" / "uploads"
    assert kwargs["local_file_fetch"] is fetch
