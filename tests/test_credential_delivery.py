"""`pincer identity` hands credentials over by email, or in the console when asked (issue #471)."""

from __future__ import annotations

import logging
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
    monkeypatch.setenv("PINCER_DATA_DIR", str(tmp_path))
    for var in map(mail.smtp_env, mail.SMTP_FIELDS):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(delivery, "console", Console(width=200, height=50))
    # No database here: `system.mail` comes from the env alone, read when the
    # registry is built, the way it would be on a fresh install.
    monkeypatch.setattr(mail, "system_mail", _system_mail_from_env)
    get_settings_relaxed.cache_clear()
    yield
    get_settings_relaxed.cache_clear()


async def _system_mail_from_env(url: str | None = None) -> mail.SystemMailSettings:
    """`system.mail` from the env each test set, with no database."""
    from pincer.config.runtime.registry import override_registry
    from pincer.services.mail.mail import _system_mail_from_env as from_env

    with override_registry([mail.SystemMailSettings]):
        return from_env()


def _answer(monkeypatch: pytest.MonkeyPatch, answer: bool, kind: delivery.SecretKind) -> list[str]:
    """Answer the console prompt with `answer`, checking it asks about `kind` and defaults to no."""
    asked: list[str] = []

    def confirm(question: str, default: bool) -> bool:
        assert default is False, "Enter alone must not show a secret"
        assert kind.noun in question
        asked.append(question)
        return answer

    monkeypatch.setattr(delivery.typer, "confirm", confirm)
    return asked


def _mail_through(monkeypatch: pytest.MonkeyPatch, send: object) -> None:
    monkeypatch.setattr(mail, "outgoing_mail", lambda settings: mail.MailTransport("SMTP", send))  # type: ignore[arg-type]


async def test_a_failed_smtp_send_goes_to_the_console_not_to_gmail(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PINCER_EMAIL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("PINCER_EMAIL_USERNAME", "pincer@example.com")
    monkeypatch.setenv("PINCER_EMAIL_PASSWORD", "app-password")
    gmail = AsyncMock()
    monkeypatch.setattr(google, "get_google_factory", lambda: pytest.fail("Gmail must not be consulted"))
    monkeypatch.setattr(tools_gmail, "google__send_message", gmail)
    asked = _answer(monkeypatch, False, delivery.PASSWORD)

    with (
        caplog.at_level(logging.DEBUG, logger=delivery.__name__),
        patch("aiosmtplib.send", side_effect=ConnectionError("connection refused")),
    ):
        delivered = await delivery.deliver("tamias", "tamias@example.com", delivery.PASSWORD, "s3cret-value")

    out, err = capsys.readouterr()
    assert delivered is False
    assert asked
    assert "Could not email the credentials to tamias@example.com via SMTP: connection refused" in out
    assert "was neither emailed nor shown" in err
    assert "pincer identity set-password tamias" in err
    # The CLI sets up no logging, so a WARNING+ record would reach the terminal with its traceback.
    assert [r.levelname for r in caplog.records if r.name == delivery.__name__] == ["DEBUG"]
    assert "s3cret-value" not in out + err
    gmail.assert_not_awaited()


async def test_partly_configured_smtp_is_named_and_skipped(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PINCER_EMAIL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(google, "get_google_factory", lambda: None)
    _answer(monkeypatch, False, delivery.API_KEY)

    assert await delivery.deliver("tamias", "tamias@example.com", delivery.API_KEY, "pnc_secret") is False

    out, err = capsys.readouterr()
    assert (
        "SMTP is only partly configured, so it is not used: PINCER_EMAIL_USERNAME, PINCER_EMAIL_PASSWORD unset" in out
    )
    assert (
        "No mail is configured (system.mail in the app settings, "
        "PINCER_EMAIL_SMTP_HOST, PINCER_EMAIL_USERNAME, PINCER_EMAIL_PASSWORD" in out
    )
    assert "pincer identity api-key tamias --force" in err


@pytest.mark.parametrize(
    ("address", "error", "shown"),
    [
        ("tamias@example.com", "(550, 'bad [smtp.example.com]')", "(550, 'bad [smtp.example.com]')"),
        ("tamias@example.com", "see [/bold] x", "see [/bold] x"),
        # A stored address single_address refuses: printed, never parsed as markup.
        ("a@x.com,[/bold]", "unused", "'a@x.com,[/bold]' is not a single email address"),
    ],
)
async def test_markup_in_an_error_or_address_is_printed_as_is(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], address: str, error: str, shown: str
) -> None:
    async def broken(to: str, subject: str, body: str) -> None:
        raise ConnectionError(error)

    _mail_through(monkeypatch, broken)
    _answer(monkeypatch, False, delivery.PASSWORD)

    assert await delivery.deliver("tamias", address, delivery.PASSWORD, "s3cret") is False
    assert shown in capsys.readouterr().out


async def test_a_stored_address_list_is_never_mailed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An address the CLI did not check (the TOML, an older install) still gets one recipient or none."""
    send = AsyncMock()
    _mail_through(monkeypatch, send)
    _answer(monkeypatch, False, delivery.PASSWORD)

    assert await delivery.deliver("carol", "a@x.com,evil@y.com", delivery.PASSWORD, "s3cret") is False
    send.assert_not_awaited()
    assert "'a@x.com,evil@y.com' is not a single email address" in capsys.readouterr().out


async def test_unreadable_mail_settings_still_offer_the_console(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The credential is already saved when it is mailed: a broken settings
    schema must not skip the console fallback."""
    from pincer.config.runtime import SettingsSchemaError

    async def broken(url: str | None = None) -> mail.SystemMailSettings:
        raise SettingsSchemaError("PINCER_EMAIL_IMAP_PORT: not a valid value for tools.email.imap_port")

    monkeypatch.setattr(mail, "system_mail", broken)
    asked = _answer(monkeypatch, True, delivery.PASSWORD)

    await delivery.deliver("tamias", "tamias@example.com", delivery.PASSWORD, "s3cret-value")

    out, _ = capsys.readouterr()
    assert "The mail settings cannot be read (PINCER_EMAIL_IMAP_PORT" in out
    assert asked
    assert "s3cret-value" in out


async def test_a_password_the_admin_typed_is_not_offered_in_the_console(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(mail, "outgoing_mail", lambda settings: None)
    monkeypatch.setattr(delivery.typer, "confirm", lambda *a, **k: pytest.fail("must not ask"))

    assert await delivery.deliver("tamias", None, delivery.PASSWORD, "typed-by-admin", admin_knows=True) is True
    out, err = capsys.readouterr()
    assert "Pass the password you set on to 'tamias' yourself" in out
    assert "typed-by-admin" not in out + err


async def test_the_email_names_the_user_and_the_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str, str]] = []

    async def send(to: str, subject: str, body: str) -> None:
        sent.append((to, subject, body))

    _mail_through(monkeypatch, send)
    assert await delivery.deliver("tamias", " tamias@example.com ", delivery.PASSWORD, "s3cret-value") is True

    [(to, subject, body)] = sent
    assert to == "tamias@example.com"
    assert subject == "Your Pincer sign-in"
    assert "Username: tamias" in body
    assert "Password: s3cret-value" in body
