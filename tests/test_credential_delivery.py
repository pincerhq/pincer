"""`pincer identity` hands credentials over by email, or in the console when asked (issue #471)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from rich.console import Console

from pincer.cli import _credential_delivery as delivery
from pincer.config import get_settings_relaxed
from pincer.integrations import google
from pincer.integrations.google import tools_gmail
from pincer.services import mail

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def _scratch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.chdir(tmp_path)  # no .env of the developer's
    for var in mail.SMTP_ENV.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(delivery, "console", Console(width=200, height=50))
    get_settings_relaxed.cache_clear()
    yield
    get_settings_relaxed.cache_clear()


def _answer(monkeypatch: pytest.MonkeyPatch, answer: bool) -> None:
    monkeypatch.setattr(delivery.typer, "confirm", lambda *args, **kwargs: answer)


async def test_a_failed_smtp_send_goes_to_the_console_not_to_gmail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PINCER_EMAIL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("PINCER_EMAIL_USERNAME", "pincer@example.com")
    monkeypatch.setenv("PINCER_EMAIL_PASSWORD", "app-password")
    gmail = AsyncMock()
    monkeypatch.setattr(google, "get_google_factory", lambda: pytest.fail("Gmail must not be consulted"))
    monkeypatch.setattr(tools_gmail, "google__send_message", gmail)
    _answer(monkeypatch, False)

    with patch("aiosmtplib.send", side_effect=ConnectionError("connection refused")):
        await delivery.deliver("tamias", "tamias@example.com", delivery.PASSWORD, "s3cret-value")

    out = capsys.readouterr().out
    assert "Could not email the credentials to tamias@example.com via SMTP: connection refused" in out
    assert "To issue a new password, run: pincer identity set-password tamias" in out
    assert "s3cret-value" not in out
    gmail.assert_not_awaited()


async def test_partly_configured_smtp_is_named_and_skipped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PINCER_EMAIL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(google, "get_google_factory", lambda: None)
    _answer(monkeypatch, False)

    await delivery.deliver("tamias", "tamias@example.com", delivery.API_KEY, "pnc_secret")

    out = capsys.readouterr().out
    assert (
        "SMTP is only partly configured, so it is not used: PINCER_EMAIL_USERNAME, PINCER_EMAIL_PASSWORD unset" in out
    )
    assert "No mail is configured (PINCER_EMAIL_SMTP_HOST, PINCER_EMAIL_USERNAME, PINCER_EMAIL_PASSWORD" in out
    assert "To issue a new API key, run: pincer identity api-key tamias --force" in out


async def test_the_email_names_the_user_and_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str, str]] = []

    async def send(to: str, subject: str, body: str) -> None:
        sent.append((to, subject, body))

    monkeypatch.setattr(mail, "outgoing_mail", lambda settings: mail.MailTransport("SMTP", send))
    await delivery.deliver("tamias", "tamias@example.com", delivery.PASSWORD, "s3cret-value")

    [(to, subject, body)] = sent
    assert to == "tamias@example.com"
    assert subject == "Your Pincer sign-in"
    assert "Username: tamias" in body
    assert "Password: s3cret-value" in body
