"""`services.mail`: SMTP from the env, else Gmail (issue #471)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from pincer.config import Settings, get_settings_relaxed
from pincer.integrations import google
from pincer.integrations.google import tools_gmail
from pincer.services import mail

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


def _settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    """Real settings read from these env variables, the way the CLI reads them."""
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    get_settings_relaxed.cache_clear()
    return get_settings_relaxed()


def _gmail_connected(monkeypatch: pytest.MonkeyPatch, services: list[str]) -> AsyncMock:
    factory = SimpleNamespace(auth=SimpleNamespace(services=services))
    monkeypatch.setattr(google, "get_google_factory", lambda: factory)
    send = AsyncMock(return_value="sent")
    monkeypatch.setattr(tools_gmail, "google__send_message", send)
    return send


def test_the_named_env_variables_are_the_ones_that_set_the_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    for field in mail.SMTP_FIELDS:
        assert field in Settings.model_fields
    settings = _settings(monkeypatch, **{mail.smtp_env(field): "set" for field in mail.SMTP_FIELDS})
    assert settings.email_smtp_host == "set"
    assert settings.email_username == "set"
    assert settings.email_password.get_secret_value() == "set"
    assert mail.smtp_missing(settings) == []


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
    settings = _settings(monkeypatch, PINCER_EMAIL_SMTP_PORT=port, **_FULL_SMTP)
    with patch("aiosmtplib.send", new_callable=AsyncMock) as send:
        await mail.send_smtp("user@example.com", "Test", "Hello", settings=settings)
    assert send.call_args.kwargs["use_tls"] is use_tls
    assert send.call_args.kwargs["start_tls"] is start_tls


async def test_send_smtp_sends_with_the_settings_and_raises_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(monkeypatch, **_FULL_SMTP)
    with patch("aiosmtplib.send", new_callable=AsyncMock) as send:
        await mail.send_smtp("user@example.com", "Test", "Hello", settings=settings)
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
        await mail.send_smtp("user@example.com", "Test", "Hello", settings=settings)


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
