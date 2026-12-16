"""Tests for configuration system."""

import base64
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from pincer.config import CacheSettings, LLMProvider, Settings, TaskSettings
from pincer.config.dsn import is_redis, redact_url


def test_settings_load_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PINCER_MAX_TOKENS", "8192")
    monkeypatch.setenv("PINCER_DEFAULT_PROVIDER", "anthropic")
    s = Settings(
        anthropic_api_key="sk-test",  # type: ignore[arg-type]
        data_dir=tmp_path,
    )
    assert s.default_provider == LLMProvider.ANTHROPIC
    assert s.anthropic_api_key.get_secret_value() == "sk-test"
    assert s.max_tokens == 8192


def test_settings_accepts_openai_only(tmp_path: Path) -> None:
    s = Settings(
        anthropic_api_key="",  # type: ignore[arg-type]
        openai_api_key="sk-openai-test",  # type: ignore[arg-type]
        data_dir=tmp_path,
        default_provider="openai",
    )
    assert s.default_provider == "openai"
    assert s.openai_api_key.get_secret_value() == "sk-openai-test"


def test_settings_no_providers_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="At least one LLM provider"):
        Settings(
            default_provider="anthropic",
            anthropic_api_key="",  # type: ignore[arg-type]
            openai_api_key="",  # type: ignore[arg-type]
            openai_compatible_base_url="",
            anthropic_compatible_base_url="",
            data_dir=tmp_path,
            _env_file=None,  # hermetic: ignore the developer's .env  # type: ignore[call-arg]
        )


def test_compatible_base_url_satisfies_validation(tmp_path: Path) -> None:
    # e.g. Ollama: no API key, just a compatible base URL.
    s = Settings(
        default_provider="ollama",
        anthropic_api_key="",  # type: ignore[arg-type]
        openai_api_key="",  # type: ignore[arg-type]
        openai_compatible_provider="ollama",
        openai_compatible_base_url="http://localhost:11434/v1",
        data_dir=tmp_path,
    )
    assert s.default_provider == "ollama"


def test_fallback_providers_from_env_comma_string(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression: PINCER_FALLBACK_PROVIDERS must parse a comma string from the
    # environment (pydantic-settings would otherwise try to JSON-decode the list).
    monkeypatch.setenv("PINCER_FALLBACK_PROVIDERS", "openai,grok")
    s = Settings(anthropic_api_key="sk-test", data_dir=tmp_path)  # type: ignore[arg-type]
    assert s.fallback_providers == ["openai", "grok"]


def test_parse_fallback_providers_comma_string() -> None:
    assert Settings.parse_fallback_providers("openai, grok ,my-claude") == ["openai", "grok", "my-claude"]


def test_parse_fallback_providers_empty() -> None:
    assert Settings.parse_fallback_providers("") == []


def test_parse_fallback_providers_list_passthrough() -> None:
    assert Settings.parse_fallback_providers(["openai", "grok"]) == ["openai", "grok"]


def test_guests_allowed_defaults_false(tmp_path: Path) -> None:
    s = Settings(
        anthropic_api_key="sk-test",  # type: ignore[arg-type]
        data_dir=tmp_path / "guests-allowed-defaults",
    )
    assert s.telegram_guests_allowed is False
    assert s.whatsapp_guests_allowed is False
    assert s.signal_guests_allowed is False


def test_data_dir_created(tmp_path: Path) -> None:
    s = Settings(
        anthropic_api_key="sk-test",  # type: ignore[arg-type]
        data_dir=tmp_path / "test-pincer",
    )
    s.ensure_dirs()
    assert (tmp_path / "test-pincer").exists()
    assert (tmp_path / "test-pincer" / "logs").exists()


# ── Regression: .env-only vars are visible through Settings ──────────────────


def test_settings_loads_var_from_dotenv_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Root-cause regression for #117.

    A PINCER_* var set only in .env (not exported to shell) must be visible
    through Settings. os.environ.get() would return "" here; Settings must not.
    """
    secret = "secret-from-dotenv-" + "x" * 32
    env_file = tmp_path / ".env"
    env_file.write_text(f"PINCER_JWT_SECRET={secret}\nPINCER_ANTHROPIC_API_KEY=sk-test\n")

    monkeypatch.delenv("PINCER_JWT_SECRET", raising=False)

    s = Settings(_env_file=str(env_file))  # type: ignore[call-arg]
    assert s.jwt_secret.get_secret_value() == secret


def test_auth_is_required_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PINCER_AUTH_DISABLED", raising=False)
    s = Settings()  # type: ignore[call-arg]
    assert s.auth_disabled is False
    assert s.jwt_secret.get_secret_value() == ""
    assert (s.jwt_access_ttl_seconds, s.jwt_refresh_ttl_seconds) == (1800, 604800)
    # The shared tokens are gone, not merely defaulted.
    assert not hasattr(s, "dashboard_token")
    assert not hasattr(s, "web_chat_token")


def test_a_short_jwt_secret_is_refused_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PINCER_JWT_SECRET", "too-short")
    with pytest.raises(ValueError, match="at least 32 characters"):
        Settings()  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("key", "error"),
    [("not base64!", "urlsafe base64"), (base64.urlsafe_b64encode(b"x" * 16).decode(), "32 bytes")],
)
def test_a_bad_settings_encryption_key_is_refused_at_startup(
    monkeypatch: pytest.MonkeyPatch, key: str, error: str
) -> None:
    monkeypatch.setenv("PINCER_SETTINGS_ENCRYPTION_KEY", key)
    with pytest.raises(ValueError, match=error):
        Settings()  # type: ignore[call-arg]


def test_a_32_byte_settings_encryption_key_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    key = base64.urlsafe_b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("PINCER_SETTINGS_ENCRYPTION_KEY", key)
    assert Settings().settings_encryption_key.get_secret_value() == key  # type: ignore[call-arg]


# ── Domain class imports ──────────────────────────────────────────────────────


def test_domain_classes_importable() -> None:
    from pincer.config import APISettings, ChannelSettings, CoreSettings, LLMSettings, ToolSettings  # noqa: F401


def test_llm_settings_zero_fields() -> None:
    from pincer.config import LLMSettings

    s = LLMSettings()
    assert s.default_model != ""


def test_channel_settings_zero_fields() -> None:
    from pincer.config import ChannelSettings

    s = ChannelSettings()
    assert s.telegram_bot_token.get_secret_value() == ""


# ── Cache backend, task broker and key prefixes (issue #404) ──────────────────


def _settings(tmp_path: Path, **kwargs: object) -> Settings:
    return Settings(anthropic_api_key="sk-test", data_dir=tmp_path, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["memory://", "memory://localhost"])
def test_memory_dsn_accepts_blank_or_localhost(value: str) -> None:
    assert str(CacheSettings(cache_backend_url=value).cache_backend_url).startswith("memory://")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "value",
    ["memory://foo", "memory:///x", "memory://localhost:1", "memory://u:p@localhost", "memory://?a=1", "http://x"],
)
def test_memory_dsn_rejects_anything_else(value: str) -> None:
    with pytest.raises(ValidationError):
        CacheSettings(cache_backend_url=value)  # type: ignore[arg-type]


def test_cache_backend_accepts_redis() -> None:
    url = CacheSettings(cache_backend_url="rediss://cache:6380/2").cache_backend_url  # type: ignore[arg-type]
    assert is_redis(url)
    assert str(url) == "rediss://cache:6380/2"


def test_memory_is_the_default_everywhere(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    assert str(s.cache_backend_url) == "memory://"
    assert str(s.task_broker_url) == "memory://"
    assert not is_redis(s.task_broker_url)
    assert s.cache_default_ttl == 300


def test_task_broker_defaults_to_cache_backend(tmp_path: Path) -> None:
    s = _settings(tmp_path, cache_backend_url="redis://redis:6379/0")
    assert str(s.task_broker_url) == "redis://redis:6379/0"


def test_task_broker_url_overrides_cache_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PINCER_CACHE_BACKEND_URL", "redis://cache:6379/0")
    monkeypatch.setenv("PINCER_TASK_BROKER_URL", "redis://broker:6379/1")
    s = _settings(tmp_path)
    assert str(s.cache_backend_url) == "redis://cache:6379/0"
    assert str(s.task_broker_url) == "redis://broker:6379/1"


def test_task_broker_can_stay_in_memory_with_a_redis_cache(tmp_path: Path) -> None:
    s = _settings(tmp_path, cache_backend_url="redis://cache:6379/0", task_broker_url="memory://")
    assert not is_redis(s.task_broker_url)


def test_cache_prefix_defaults_to_environment_service_template(tmp_path: Path) -> None:
    s = _settings(tmp_path)
    assert s.cache_prefix == "{environment}:{service}"
    assert s.task_prefix == "{environment}:{service}"


def test_task_prefix_defaults_to_cache_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PINCER_CACHE_PREFIX", "{environment}:{service}:shared")
    assert _settings(tmp_path).task_prefix == "{environment}:{service}:shared"


def test_task_prefix_set_in_env_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PINCER_CACHE_PREFIX", "{environment}:{service}:shared")
    monkeypatch.setenv("PINCER_TASK_PREFIX", "{environment}:{service}:tasks")
    s = _settings(tmp_path)
    assert s.cache_prefix == "{environment}:{service}:shared"
    assert s.task_prefix == "{environment}:{service}:tasks"


@pytest.mark.parametrize("value", ["{environment}:{service}:custom", "prod:pincer:custom", "{service}"])
def test_prefixes_accept_valid_templates(tmp_path: Path, value: str) -> None:
    assert _settings(tmp_path, cache_prefix=value).cache_prefix == value
    assert TaskSettings(task_prefix=value).task_prefix == value


@pytest.mark.parametrize(
    ("value", "match"),
    [
        ("{foo}:{service}", "unknown placeholder"),
        ("{}:{service}", "positional"),
        ("{environment!r}:{service}", "conversion or format spec"),
        ("{environment:>10}", "conversion or format spec"),
        ("", "must not be empty"),
        ("{environment}:{service}:", "start or end with ':'"),
        (":{environment}", "start or end with ':'"),
        ("{environment}::{service}", "empty segments"),
        ("{{tag}}:{service}", "literal braces"),
        ("{environment} {service}", "whitespace"),
        ("{environment", "not a valid template"),
    ],
)
def test_prefixes_reject_invalid_templates(tmp_path: Path, value: str, match: str) -> None:
    with pytest.raises(ValidationError, match=f"cache_prefix.*{match}|{match}"):
        _settings(tmp_path, cache_prefix=value)
    with pytest.raises(ValidationError, match=match):
        TaskSettings(task_prefix=value)


@pytest.mark.parametrize(
    ("environment", "match"),
    [("my env", "whitespace"), ("", "start or end with ':'"), ("a::b", "empty segments"), ("{x}", "braces")],
)
@pytest.mark.parametrize("backend", ["memory://", "redis://localhost:6379/0"])
def test_prefix_is_rendered_with_the_real_environment(
    tmp_path: Path, environment: str, match: str, backend: str
) -> None:
    """Memory backends name keys like Redis does, so a bad environment fails at startup on both."""
    with pytest.raises(ValidationError, match=match):
        _settings(tmp_path, cache_backend_url=backend, environment=environment)


def test_prefix_renders_from_real_environment(tmp_path: Path) -> None:
    s = _settings(tmp_path, cache_backend_url="redis://localhost:6379/0", environment="Production")
    assert s.environment == "Production"


@pytest.mark.parametrize(
    ("name", "replacement"),
    [("PINCER_TASK_BROKER", "PINCER_CACHE_BACKEND_URL"), ("PINCER_REDIS_PREFIX", "PINCER_CACHE_PREFIX")],
)
def test_removed_backend_settings_are_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, replacement: str
) -> None:
    from pincer.config.cache import legacy_cache_settings

    assert legacy_cache_settings(tmp_path) == []
    monkeypatch.setenv(name, "redis")
    (message,) = legacy_cache_settings(tmp_path)
    assert f"{name} in the environment is no longer read" in message
    assert replacement in message


def test_removed_backend_settings_found_in_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pincer.config.cache import legacy_cache_settings

    # The .env files Settings reads (the test suite turns them off by default).
    monkeypatch.setitem(Settings.model_config, "env_file", ("../.env", ".env"))
    (tmp_path / ".env").write_text("PINCER_REDIS_PREFIX=prod:pincer\nPINCER_TASK_BROKER_URL=redis://r:6379/0\n")
    (message,) = legacy_cache_settings(tmp_path)
    assert message.startswith(f"PINCER_REDIS_PREFIX in {tmp_path / '.env'}")


def test_redact_url_hides_the_password() -> None:
    assert redact_url("redis://:s3cret@redis:6379/0") == "redis://:***@redis:6379/0"
    assert redact_url("redis://user:s3cret@redis:6379/0") == "redis://user:***@redis:6379/0"
    assert redact_url("redis://redis:6379/0") == "redis://redis:6379/0"


def test_tool_settings_zero_fields() -> None:
    from pincer.config import ToolSettings

    s = ToolSettings()
    assert s.shell_enabled is True


def test_api_settings_zero_fields() -> None:
    from pincer.config import APISettings

    s = APISettings()
    assert s.dashboard_port == 8080


def test_core_settings_zero_fields() -> None:
    from pincer.config import CoreSettings

    s = CoreSettings()
    assert s.log_level is not None


# ── Backward-compat public API ────────────────────────────────────────────────


def test_public_api_importable() -> None:
    from pincer.config import (  # noqa: F401
        LLMProvider,
        LogLevel,
        Settings,
        get_settings,
        get_settings_relaxed,
    )


# ── get_settings_relaxed works without LLM key ───────────────────────────────


def test_get_settings_relaxed_no_llm_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pincer.config import get_settings_relaxed

    monkeypatch.chdir(tmp_path)  # no .env file here — isolates from project root
    monkeypatch.delenv("PINCER_ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("PINCER_OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("PINCER_GROK_API_KEY", raising=False)

    get_settings_relaxed.cache_clear()
    try:
        s = get_settings_relaxed()
        assert s.anthropic_api_key.get_secret_value() == ""
    finally:
        get_settings_relaxed.cache_clear()


# ── Validators work after moving to domain classes ────────────────────────────


def test_parse_slack_allowlist_comma_string() -> None:
    result = Settings.parse_slack_allowlist("U123,U456, U789")
    assert result == ["U123", "U456", "U789"]


def test_parse_slack_allowlist_empty() -> None:
    result = Settings.parse_slack_allowlist("")
    assert result == []


def test_parse_slack_allowlist_list_passthrough() -> None:
    result = Settings.parse_slack_allowlist(["U123", "U456"])
    assert result == ["U123", "U456"]


def test_voice_max_response_tokens_defaults_to_1024(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Room for thinking by default (issue #345). Immune to the environment and to a developer's .env."""
    monkeypatch.delenv("PINCER_VOICE_MAX_RESPONSE_TOKENS", raising=False)
    s = Settings(
        anthropic_api_key="sk-test",  # type: ignore[arg-type]
        data_dir=tmp_path,
        _env_file=None,  # type: ignore[call-arg]
    )
    assert s.voice_max_response_tokens == 1024


@pytest.mark.parametrize(("value", "accepted"), [(31, False), (32, True), (128_000, True), (128_001, False)])
def test_voice_max_response_tokens_bounds(tmp_path: Path, value: int, accepted: bool) -> None:
    def build() -> Settings:
        return Settings(
            anthropic_api_key="sk-test",  # type: ignore[arg-type]
            data_dir=tmp_path,
            voice_max_response_tokens=value,
            _env_file=None,  # type: ignore[call-arg]
        )

    if accepted:
        assert build().voice_max_response_tokens == value
    else:
        with pytest.raises(ValidationError, match="voice_max_response_tokens"):
            build()


def _settings_from_env(tmp_path: Path) -> Settings:
    return Settings(
        anthropic_api_key="sk-test",  # type: ignore[arg-type]
        data_dir=tmp_path,
        _env_file=None,  # type: ignore[call-arg]
    )


def test_effort_and_thinking_default_to_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset sends nothing, so the model keeps its own default (issue #345)."""
    monkeypatch.delenv("PINCER_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("PINCER_THINKING", raising=False)
    s = _settings_from_env(tmp_path)
    assert (s.reasoning_effort, s.thinking) == ("", "")


@pytest.mark.parametrize(
    ("env", "value"),
    [
        *(("PINCER_REASONING_EFFORT", v) for v in ("", "low", "medium", "high", "xhigh", "max")),
        *(("PINCER_THINKING", v) for v in ("", "adaptive", "disabled")),
        *(("PINCER_VOICE_REASONING_EFFORT", v) for v in ("", "low", "medium", "high", "xhigh", "max")),
        *(("PINCER_VOICE_THINKING", v) for v in ("", "adaptive", "disabled")),
        *(("PINCER_SUMMARY_REASONING_EFFORT", v) for v in ("", "low", "medium", "high", "xhigh", "max")),
        *(("PINCER_SUMMARY_THINKING", v) for v in ("", "adaptive", "disabled")),
    ],
)
def test_effort_and_thinking_accept_their_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: str, value: str
) -> None:
    monkeypatch.setenv(env, value)
    s = _settings_from_env(tmp_path)
    assert getattr(s, env.removeprefix("PINCER_").lower()) == value


@pytest.mark.parametrize(
    ("env", "value"),
    [
        ("PINCER_REASONING_EFFORT", "minimal"),  # an OpenAI level, not a setting value
        ("PINCER_REASONING_EFFORT", "LOW"),
        ("PINCER_THINKING", "enabled"),
        ("PINCER_THINKING", "on"),
        ("PINCER_VOICE_THINKING", "enabled"),
        ("PINCER_VOICE_THINKING", "on"),
        ("PINCER_SUMMARY_REASONING_EFFORT", "minimal"),
        ("PINCER_SUMMARY_REASONING_EFFORT", "LOW"),
        ("PINCER_SUMMARY_THINKING", "enabled"),
        ("PINCER_SUMMARY_THINKING", "on"),
    ],
)
def test_effort_and_thinking_reject_other_values_at_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: str, value: str
) -> None:
    monkeypatch.setenv(env, value)
    with pytest.raises(ValidationError, match=env.removeprefix("PINCER_").lower()):
        _settings_from_env(tmp_path)


def test_voice_thinking_defaults_to_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset inherits PINCER_THINKING (issue #345)."""
    monkeypatch.delenv("PINCER_VOICE_THINKING", raising=False)
    assert _settings_from_env(tmp_path).voice_thinking == ""


def test_summary_effort_and_thinking_default_to_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset inherits PINCER_REASONING_EFFORT / PINCER_THINKING (issue #345)."""
    monkeypatch.delenv("PINCER_SUMMARY_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("PINCER_SUMMARY_THINKING", raising=False)
    s = _settings_from_env(tmp_path)
    assert (s.summary_reasoning_effort, s.summary_thinking) == ("", "")


# ── WhatsApp session store / account ──────────────────────────────


def _wa_settings(tmp_path: Path, **kw: object) -> Settings:
    return Settings(anthropic_api_key="sk-test", data_dir=tmp_path, **kw)  # type: ignore[arg-type]


def test_whatsapp_session_defaults_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PINCER_WHATSAPP_SESSION_DB", raising=False)
    monkeypatch.delenv("PINCER_WHATSAPP_JID", raising=False)
    s = _wa_settings(tmp_path, _env_file=None)
    assert s.whatsapp_session_db.get_secret_value() == ""
    assert s.whatsapp_jid == ""


@pytest.mark.parametrize("url", ["postgres://u:p@h/db?search_path=wa", "postgresql://u:p@h/db"])
def test_whatsapp_session_db_accepts_postgres(tmp_path: Path, url: str) -> None:
    assert _wa_settings(tmp_path, whatsapp_session_db=url).whatsapp_session_db.get_secret_value() == url


@pytest.mark.parametrize("url", ["sqlite:///data/wa.db", "/data/pincer-wa.db", "mysql://u:s3cret@h/db"])
def test_whatsapp_session_db_rejects_other_schemes(tmp_path: Path, url: str) -> None:
    from pincer.exceptions import ConfigError

    with pytest.raises((ConfigError, ValidationError), match="PINCER_WHATSAPP_SESSION_DB") as exc:
        _wa_settings(tmp_path, whatsapp_session_db=url)
    assert "s3cret" not in str(exc.value)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+49 151 2345-678", "491512345678"),
        ("491512345678", "491512345678"),
        ("+49 (0) 151 234567", "49151234567"),
        ("", ""),
    ],
)
def test_whatsapp_jid_normalised(tmp_path: Path, raw: str, expected: str) -> None:
    assert _wa_settings(tmp_path, whatsapp_jid=raw).whatsapp_jid == expected


@pytest.mark.parametrize("raw", ["491512345678@s.whatsapp.net", "٣٤٥٦٧٨", "49151²", "4915", "4" * 16])
def test_whatsapp_jid_rejects_non_numbers(tmp_path: Path, raw: str) -> None:
    from pincer.exceptions import ConfigError

    with pytest.raises((ConfigError, ValidationError), match="PINCER_WHATSAPP_JID"):
        _wa_settings(tmp_path, whatsapp_jid=raw)


@pytest.mark.parametrize("raw", ["0049151234567", "0151 234567"])
def test_whatsapp_jid_rejects_00_and_trunk_zero(tmp_path: Path, raw: str) -> None:
    from pincer.exceptions import ConfigError

    with pytest.raises((ConfigError, ValidationError), match="E.164"):
        _wa_settings(tmp_path, whatsapp_jid=raw)


@pytest.mark.parametrize(
    "url", ["postgres://u:s3cret@[db:5432/x", "postgres://u:s3cret@h:99999/db", "postgres://u:s3cret@h:abc/db"]
)
def test_whatsapp_session_db_rejects_malformed_url(tmp_path: Path, url: str) -> None:
    from pincer.exceptions import ConfigError

    with pytest.raises((ConfigError, ValidationError), match="is not a valid URL") as exc:
        _wa_settings(tmp_path, whatsapp_session_db=url)
    assert "s3cret" not in str(exc.value)


def test_whatsapp_session_db_requires_a_host(tmp_path: Path) -> None:
    from pincer.exceptions import ConfigError

    with pytest.raises((ConfigError, ValidationError), match="has no host"):
        _wa_settings(tmp_path, whatsapp_session_db="postgres:///db")
    url = "postgres:///db?host=/var/run/postgresql"
    assert _wa_settings(tmp_path, whatsapp_session_db=url).whatsapp_session_db.get_secret_value() == url


@pytest.mark.parametrize("url", ['"postgres://u:s3cret@h/db"', "u:s3cret@h:5432/db?x=http://y"])
def test_whatsapp_session_db_never_echoes_a_malformed_scheme(tmp_path: Path, url: str) -> None:
    from pincer.exceptions import ConfigError

    with pytest.raises((ConfigError, ValidationError), match="<invalid>") as exc:
        _wa_settings(tmp_path, whatsapp_session_db=url)
    assert "s3cret" not in str(exc.value)
    assert "postgres" not in str(exc.value).split("got scheme")[-1]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("POSTGRES://u:P@h/DB", "postgres://u:P@h/DB"),
        ("PostgreSQL://u:p@h/db?search_path=WA", "postgresql://u:p@h/db?search_path=WA"),
    ],
)
def test_whatsapp_session_db_lowercases_scheme_only(tmp_path: Path, url: str, expected: str) -> None:
    assert _wa_settings(tmp_path, whatsapp_session_db=url).whatsapp_session_db.get_secret_value() == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("postgres://h/db", True),
        ("postgresql://h/db", True),
        ("POSTGRES://h/db", True),
        ("postgres:/h/db", False),
        ("sqlite:///x.db", False),
        ("", False),
    ],
)
def test_is_postgres_url(value: str, expected: bool) -> None:
    from pincer.config.channels import is_postgres_url

    assert is_postgres_url(value) is expected


def test_config_does_not_import_the_cache_package() -> None:
    """core depends on config, not the other way round: the prefix rules live in pincer.config.prefix."""
    import subprocess
    import sys

    code = "import sys, pincer.config; print(any(m.startswith('pincer.core.cache') for m in sys.modules))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


@pytest.mark.parametrize("field", ["cache_backend_url", "task_broker_url"])
def test_invalid_backend_url_error_hides_the_password(field: str) -> None:
    """A typo in a credentialed URL must not print the password (pydantic's `input_value`)."""
    from pydantic import ValidationError

    from pincer.config.cache import CacheSettings
    from pincer.config.tasks import TaskSettings

    model = CacheSettings if field == "cache_backend_url" else TaskSettings
    with pytest.raises(ValidationError) as exc:
        model(**{field: "redis://:hunter2@h:abc/0"})
    assert "hunter2" not in str(exc.value)
    assert field in str(exc.value)


def test_the_prompt_cache_ttl_defaults_to_five_minutes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PINCER_PROMPT_CACHE_TTL", raising=False)
    assert _settings_from_env(tmp_path).prompt_cache_ttl == "5m"


@pytest.mark.parametrize("value", ["5m", "1h"])
def test_the_prompt_cache_ttl_takes_the_two_lifetimes_the_api_accepts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PINCER_PROMPT_CACHE_TTL", value)
    assert _settings_from_env(tmp_path).prompt_cache_ttl == value


@pytest.mark.parametrize("value", ["30m", "1H", "5M", " 1h", "1d", "60", "true"])
def test_any_other_prompt_cache_ttl_fails_the_load_naming_both_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("PINCER_PROMPT_CACHE_TTL", value)
    with pytest.raises(ValidationError, match="prompt_cache_ttl") as error:
        _settings_from_env(tmp_path)
    assert "'5m'" in str(error.value)
    assert "'1h'" in str(error.value)


def test_an_empty_prompt_cache_ttl_fails_the_load_but_an_empty_variable_is_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passed to the constructor (or set in a file) an empty value is refused. An empty environment variable
    is ignored by the loader, like every setting's: it means unset, so the default: 5m, not 1h."""
    with pytest.raises(ValidationError, match="prompt_cache_ttl"):
        Settings(prompt_cache_ttl="", data_dir=tmp_path, _env_file=None)  # type: ignore[arg-type, call-arg]
    monkeypatch.setenv("PINCER_PROMPT_CACHE_TTL", "")
    assert _settings_from_env(tmp_path).prompt_cache_ttl == "5m"


def test_the_compatible_endpoint_sends_a_bearer_key_unless_the_x_api_key_header_is_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PINCER_ANTHROPIC_COMPATIBLE_X_API_KEY_HEADER", raising=False)
    assert _settings_from_env(tmp_path).anthropic_compatible_x_api_key_header is False
    monkeypatch.setenv("PINCER_ANTHROPIC_COMPATIBLE_X_API_KEY_HEADER", "true")
    assert _settings_from_env(tmp_path).anthropic_compatible_x_api_key_header is True
