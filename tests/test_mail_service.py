"""`services.mail`: SMTP through `system.mail` (app settings or the env), else
Gmail (issues #471, #501)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from pincer.config import Settings, get_settings_relaxed
from pincer.config.main import _RelaxedSettings
from pincer.config.runtime import APP
from pincer.config.runtime.registry import override_registry
from pincer.config.runtime.resolve import Layers, Resolved
from pincer.integrations import google
from pincer.integrations.google import tools_gmail
from pincer.services import mail
from pincer.services.mail import SystemMailSettings

if TYPE_CHECKING:
    from pathlib import Path

_FULL_SMTP = {
    "PINCER_EMAIL_SMTP_HOST": "smtp.example.com",
    "PINCER_EMAIL_USERNAME": "pincer@example.com",
    "PINCER_EMAIL_PASSWORD": "app-password",
}


@pytest.fixture(autouse=True)
def _scratch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)  # no .env of the developer's
    monkeypatch.setenv("PINCER_DATA_DIR", str(tmp_path))
    for var in (*_FULL_SMTP, "PINCER_EMAIL_SMTP_PORT", "PINCER_EMAIL_FROM"):
        monkeypatch.delenv(var, raising=False)
    get_settings_relaxed.cache_clear()
    yield
    get_settings_relaxed.cache_clear()


def _settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> SystemMailSettings:
    """`system.mail` resolved from these env variables alone (no stored rows),
    the way the registry reads them at startup."""
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    with override_registry([SystemMailSettings]) as registry:
        ns = registry.by_namespace[SystemMailSettings.settings_namespace]
        return Resolved(ns, Layers.of([])).model()  # type: ignore[return-value]


def _gmail_connected(monkeypatch: pytest.MonkeyPatch, services: list[str]) -> AsyncMock:
    factory = SimpleNamespace(auth=SimpleNamespace(services=services))
    monkeypatch.setattr(google, "get_google_factory", lambda: factory)
    send = AsyncMock(return_value="sent")
    monkeypatch.setattr(tools_gmail, "google__send_message", send)
    return send


def test_the_named_env_variables_are_the_ones_that_set_the_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    assert [mail.smtp_env(field) for field in mail.SMTP_FIELDS] == list(_FULL_SMTP)
    system = _settings(monkeypatch, **{mail.smtp_env(field): "set" for field in mail.SMTP_FIELDS})
    assert system.smtp_host == "set"
    assert system.username == "set"
    assert system.password.get_secret_value() == "set"
    assert mail.smtp_missing(system) == []


def test_the_canonical_names_set_the_fields_too(monkeypatch: pytest.MonkeyPatch) -> None:
    system = _settings(
        monkeypatch,
        PINCER_SYSTEM__MAIL__SMTP_HOST="smtp.example.com",
        PINCER_SYSTEM__MAIL__SMTP_PORT="465",
        PINCER_EMAIL_FROM="Pincer <pincer@example.com>",
    )
    assert (system.smtp_host, system.smtp_port, system.from_addr) == (
        "smtp.example.com",
        465,
        "Pincer <pincer@example.com>",
    )


async def test_an_app_setting_beats_the_env(monkeypatch: pytest.MonkeyPatch, migrated_db: str) -> None:
    from pincer.services.settings import SettingsService

    for var, value in _FULL_SMTP.items():
        monkeypatch.setenv(var, value)
    with override_registry([SystemMailSettings]):
        await SettingsService(migrated_db).update(SystemMailSettings, APP, {"smtp_host": "relay.internal"})
        system = await mail.system_mail(migrated_db)
    assert system.smtp_host == "relay.internal"
    assert system.username == "pincer@example.com"
    assert mail.smtp_missing(system) == []


@pytest.mark.parametrize(
    ("unset", "missing"),
    [
        ((), []),
        (("PINCER_EMAIL_SMTP_HOST",), ["PINCER_EMAIL_SMTP_HOST"]),
        (("PINCER_EMAIL_USERNAME", "PINCER_EMAIL_PASSWORD"), ["PINCER_EMAIL_USERNAME", "PINCER_EMAIL_PASSWORD"]),
    ],
)
def test_smtp_missing_names_the_unset_variables(
    monkeypatch: pytest.MonkeyPatch, unset: tuple[str, ...], missing: list[str]
) -> None:
    env = {var: value for var, value in _FULL_SMTP.items() if var not in unset}
    assert mail.smtp_missing(_settings(monkeypatch, **env)) == missing


@pytest.mark.parametrize(
    "value",
    ["alice@example.com", "  alice@example.com  ", "first.last+tag@sub.example.co.uk"],
)
def test_single_address_accepts_one_bare_address(value: str) -> None:
    assert mail.single_address(value) == value.strip()


@pytest.mark.parametrize(
    "value",
    [
        "a@x.com,evil@y.com",
        "a@x.com;evil@y.com",
        "a@x.com evil@y.com",
        "Alice <a@x.com>",
        "<a@x.com>",
        '"a@x.com"',
        "a@x.com\r\nBcc: evil@y.com",
        "a@b@x.com",
        "@x.com",
        "alice@localhost",
        "alice",
        "",
    ],
)
def test_single_address_refuses_anything_else(value: str) -> None:
    assert mail.single_address(value) is None


@pytest.mark.parametrize(
    ("port", "use_tls", "start_tls"),
    [
        ("465", True, False),  # implicit TLS
        ("587", False, True),  # STARTTLS required
        ("25", False, None),  # STARTTLS whenever offered; never an explicit no
        ("2525", False, None),
    ],
)
async def test_send_smtp_never_turns_tls_off(
    monkeypatch: pytest.MonkeyPatch, port: str, use_tls: bool, start_tls: bool | None
) -> None:
    account = _settings(monkeypatch, PINCER_EMAIL_SMTP_PORT=port, **_FULL_SMTP)
    with patch("aiosmtplib.send", new_callable=AsyncMock) as send:
        await mail.send_smtp("user@example.com", "Test", "Hello", account=account)
    assert send.call_args.kwargs["use_tls"] is use_tls
    assert send.call_args.kwargs["start_tls"] is start_tls


async def test_send_smtp_sends_with_the_settings_and_raises_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _settings(monkeypatch, **_FULL_SMTP)
    with patch("aiosmtplib.send", new_callable=AsyncMock) as send:
        await mail.send_smtp("user@example.com", "Test", "Hello", account=account)
    assert send.call_args.kwargs["hostname"] == "smtp.example.com"
    assert send.call_args.kwargs["username"] == "pincer@example.com"
    assert send.call_args.kwargs["password"] == "app-password"
    message = send.call_args.args[0]
    assert message["To"] == "user@example.com"
    assert message["From"] == "pincer@example.com"
    assert message.get_content().strip() == "Hello"

    with (
        patch("aiosmtplib.send", side_effect=ConnectionError("refused")),
        pytest.raises(ConnectionError, match="refused"),
    ):
        await mail.send_smtp("user@example.com", "Test", "Hello", account=account)


async def test_smtp_wins_over_gmail(monkeypatch: pytest.MonkeyPatch) -> None:
    gmail = _gmail_connected(monkeypatch, ["gmail"])
    transport = mail.outgoing_mail(_settings(monkeypatch, **_FULL_SMTP))
    assert transport is not None
    assert transport.name == "SMTP"
    with patch("aiosmtplib.send", new_callable=AsyncMock) as smtp:
        await transport.send("a@example.com", "Subject", "Body")
    smtp.assert_awaited_once()
    gmail.assert_not_awaited()


async def test_gmail_is_used_when_smtp_is_not_fully_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    gmail = _gmail_connected(monkeypatch, ["calendar", "gmail"])
    env = {var: value for var, value in _FULL_SMTP.items() if var != "PINCER_EMAIL_PASSWORD"}
    transport = mail.outgoing_mail(_settings(monkeypatch, **env))
    assert transport is not None
    assert transport.name == "Gmail"
    await transport.send("a@example.com", "Subject", "Body")
    assert gmail.await_args.args[1:] == ("a@example.com", "Subject", "Body")


@pytest.mark.parametrize("factory", [None, SimpleNamespace(auth=SimpleNamespace(services=["calendar"]))])
def test_no_transport_without_smtp_or_gmail(monkeypatch: pytest.MonkeyPatch, factory: object) -> None:
    monkeypatch.setattr(google, "get_google_factory", lambda: factory)
    assert mail.outgoing_mail(_settings(monkeypatch)) is None


def test_a_broken_google_setup_means_no_gmail(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> None:
        raise ValueError("bad [integrations.google] config")

    monkeypatch.setattr(google, "get_google_factory", broken)
    assert mail.outgoing_mail(_settings(monkeypatch)) is None


async def test_system_mail_falls_back_to_the_env_when_the_database_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for var, value in _FULL_SMTP.items():
        monkeypatch.setenv(var, value)
    with override_registry([SystemMailSettings]):
        system = await mail.system_mail(f"sqlite+aiosqlite:///{tmp_path}/missing/pincer.db")
    assert (system.smtp_host, system.username) == ("smtp.example.com", "pincer@example.com")
    assert mail.smtp_missing(system) == []
    assert "using the env values only" in caplog.text


def test_dotenv_beats_the_parent_dotenv_as_settings_does(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from pincer.config.legacy_env import find_env_setting

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (tmp_path / ".env").write_text(
        "PINCER_EMAIL_SMTP_HOST=parent.example.com\nPINCER_EMAIL_USERNAME=parent@example.com\nPINCER_LOG_LEVEL=DEBUG\n"
    )
    (app_dir / ".env").write_text("PINCER_EMAIL_SMTP_HOST=app.example.com\nPINCER_LOG_LEVEL=WARNING\n")
    monkeypatch.chdir(app_dir)
    for config in (Settings.model_config, _RelaxedSettings.model_config):
        monkeypatch.setitem(config, "env_file", ("../.env", ".env"))
    monkeypatch.delenv("PINCER_LOG_LEVEL", raising=False)
    get_settings_relaxed.cache_clear()

    # Settings itself: the app's .env overrides the parent's.
    assert get_settings_relaxed().log_level == "WARNING"
    system = _settings(monkeypatch)
    assert system.smtp_host == "app.example.com"
    assert system.username == "parent@example.com"  # only in the parent's
    found = find_env_setting("PINCER_EMAIL_SMTP_HOST")
    assert found is not None
    assert found.value == "app.example.com"
