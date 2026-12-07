"""`services.mail`: SMTP from the env, else Gmail (issue #471)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pincer.integrations import google
from pincer.integrations.google import tools_gmail
from pincer.services import mail


def _settings(host: str = "smtp.example.com", username: str = "pincer@example.com", password: str = "pass"):
    s = MagicMock()
    s.email_from = ""
    s.email_smtp_host = host
    s.email_smtp_port = 587
    s.email_username = username
    s.email_password.get_secret_value.return_value = password
    return s


def _gmail_connected(monkeypatch: pytest.MonkeyPatch, services: list[str]) -> AsyncMock:
    factory = SimpleNamespace(auth=SimpleNamespace(services=services))
    monkeypatch.setattr(google, "get_google_factory", lambda: factory)
    send = AsyncMock(return_value="sent")
    monkeypatch.setattr(tools_gmail, "google__send_message", send)
    return send


@pytest.mark.parametrize(
    ("host", "username", "password", "missing"),
    [
        ("smtp.example.com", "me@example.com", "pass", []),
        ("", "me@example.com", "pass", ["PINCER_EMAIL_SMTP_HOST"]),
        ("smtp.example.com", "", "", ["PINCER_EMAIL_USERNAME", "PINCER_EMAIL_PASSWORD"]),
    ],
)
def test_smtp_missing_names_the_unset_variables(host: str, username: str, password: str, missing: list[str]) -> None:
    assert mail.smtp_missing(_settings(host, username, password)) == missing


async def test_send_smtp_raises_and_uses_the_settings_it_is_given() -> None:
    with patch("aiosmtplib.send", new_callable=AsyncMock) as send:
        await mail.send_smtp("user@example.com", "Test", "Hello", settings=_settings())
    assert send.call_args.kwargs["hostname"] == "smtp.example.com"
    assert send.call_args.kwargs["start_tls"] is True
    message = send.call_args.args[0]
    assert message["To"] == "user@example.com"
    assert message["From"] == "pincer@example.com"
    assert message.get_content().strip() == "Hello"

    with (
        patch("aiosmtplib.send", side_effect=ConnectionError("refused")),
        pytest.raises(ConnectionError, match="refused"),
    ):
        await mail.send_smtp("user@example.com", "Test", "Hello", settings=_settings())


async def test_smtp_wins_over_gmail(monkeypatch: pytest.MonkeyPatch) -> None:
    gmail = _gmail_connected(monkeypatch, ["gmail"])
    transport = mail.outgoing_mail(_settings())
    assert transport is not None
    assert transport.name == "SMTP"
    with patch("aiosmtplib.send", new_callable=AsyncMock) as smtp:
        await transport.send("a@example.com", "Subject", "Body")
    smtp.assert_awaited_once()
    gmail.assert_not_awaited()


async def test_gmail_is_used_when_smtp_is_not_fully_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    gmail = _gmail_connected(monkeypatch, ["calendar", "gmail"])
    transport = mail.outgoing_mail(_settings(password=""))
    assert transport is not None
    assert transport.name == "Gmail"
    await transport.send("a@example.com", "Subject", "Body")
    assert gmail.await_args.args[1:] == ("a@example.com", "Subject", "Body")


@pytest.mark.parametrize("factory", [None, SimpleNamespace(auth=SimpleNamespace(services=["calendar"]))])
def test_no_transport_without_smtp_or_gmail(monkeypatch: pytest.MonkeyPatch, factory: object) -> None:
    monkeypatch.setattr(google, "get_google_factory", lambda: factory)
    assert mail.outgoing_mail(_settings(host="")) is None


def test_a_broken_google_setup_means_no_gmail(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> None:
        raise ValueError("bad [integrations.google] config")

    monkeypatch.setattr(google, "get_google_factory", broken)
    assert mail.outgoing_mail(_settings(host="")) is None
