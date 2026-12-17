"""Outgoing mail: SMTP through a given account, and the instance's own mail.

`send_smtp` sends through any SMTP account: an identity's mailbox (the
`email_send` tool) or the instance's sender, `system.mail`. Pincer's own
transactional mail (identity credentials, ops alerts) goes through
`system.mail` only: `system_mail()` reads it, and `outgoing_mail` turns it
into a way to send, falling back to the Google Workspace integration's Gmail.
"""

from __future__ import annotations

import asyncio
import email.policy
import email.utils
import logging
from dataclasses import dataclass
from email.message import EmailMessage
from functools import partial
from typing import TYPE_CHECKING, Literal, Protocol

from pincer.services.mail.settings import SystemMailSettings
from pincer.tools.attachments import Attachment, attachment_part

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pydantic import SecretStr

logger = logging.getLogger(__name__)


class SmtpAccount(Protocol):
    """What SMTP sending needs: `EmailAccount` and `SystemMailSettings` both have it."""

    @property
    def smtp_host(self) -> str: ...
    @property
    def smtp_port(self) -> int: ...
    @property
    def username(self) -> str: ...
    @property
    def password(self) -> SecretStr: ...
    @property
    def from_addr(self) -> str: ...


# For messages sent as bytes. aiosmtplib only negotiates 8BITMIME (and downgrades
# to 7bit when the server lacks it) for a message object; raw bytes go straight to
# sendmail. So serialise 7-bit-safe: 8-bit text parts, e.g. in an embedded .eml,
# are re-encoded, and the body is quoted-printable (build_smtp_message).
_SMTP_7BIT = email.policy.SMTP.clone(cte_type="7bit")


@dataclass(frozen=True)
class MailTransport:
    """A configured way to send mail.

    Attributes:
        name: What the admin is told it went through.
        send: Sends one plain-text email ``(to, subject, body)``; raises on failure.
    """

    name: Literal["SMTP", "Gmail"]
    send: Callable[[str, str, str], Awaitable[object]]


def smtp_env(field: str) -> str:
    """The env variable an operator knows for a `system.mail` field: its old
    `PINCER_EMAIL_*` alias (e.g. PINCER_EMAIL_SMTP_HOST), else the canonical
    `PINCER_SYSTEM__MAIL__*` name. Both set the field."""
    from pincer.config.runtime import get_registry

    canonical, *aliases = get_registry().by_key[f"{SystemMailSettings.settings_namespace}.{field}"].env_names
    return next((name for name in aliases if name.startswith("PINCER_EMAIL_")), canonical)


def smtp_missing(system: SystemMailSettings) -> list[str]:
    """The env variables of the `system.mail` fields that are unset; empty when SMTP is configured."""
    return [smtp_env(field) for field in system.missing()]


async def system_mail(url: str | None = None) -> SystemMailSettings:
    """The instance's sender, resolved from the app settings and the env.

    When the database cannot be read, the env values alone: mail that says
    something is wrong (an ops alert) must not depend on the database being up.
    """
    from pincer.services.settings import SettingsService

    try:
        return await SettingsService(url).get(SystemMailSettings)
    except Exception:
        logger.warning("Could not read the system.mail app settings; using the env values only", exc_info=True)
        return _system_mail_from_env()


def _system_mail_from_env() -> SystemMailSettings:
    from pincer.config.runtime.resolve import Layers, Resolved, namespace_spec

    return Resolved(namespace_spec(SystemMailSettings), Layers.of([])).model()  # type: ignore[return-value]


def single_address(value: str) -> str | None:
    """`value` when it is exactly one bare email address, else None.

    Rejects lists (``a@x.com,b@y.com``), display names and anything else that
    could put a second recipient in the To header.
    """
    candidate = value.strip()
    if not candidate or any(c.isspace() or c in ',;<>"' for c in candidate):
        return None
    if email.utils.parseaddr(candidate)[1] != candidate:
        return None
    local, at, domain = candidate.rpartition("@")
    return candidate if at and local and "." in domain and "@" not in local else None


def build_smtp_message(from_: str, to: str, subject: str, body: str, cc: str, files: list[Attachment]) -> EmailMessage:
    message = EmailMessage()
    message["From"] = from_
    message["To"] = to
    message["Subject"] = subject
    if cc:
        message["Cc"] = cc
    if files and not body.isascii():
        # A message with attachments is sent as pre-serialised bytes, which skips
        # aiosmtplib's 8BITMIME check: keep the body 7-bit (see _SMTP_7BIT).
        message.set_content(body, cte="quoted-printable")
    else:
        message.set_content(body)
    if files:
        message.make_mixed()
        for f in files:
            # A MIME part, which EmailMessage takes at runtime; the stubs want an EmailMessage.
            message.attach(attachment_part(f))  # type: ignore[arg-type]
    return message


async def send_smtp(
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    files: list[Attachment] | None = None,
    *,
    account: SmtpAccount,
) -> None:
    """Send one email through `account`'s SMTP server.

    Args:
        to: The recipients, as a To header value.
        subject: The subject.
        body: The plain-text body.
        cc: The Cc recipients, as a Cc header value; empty for none.
        files: Attachments, already loaded.
        account: The SMTP server and login: an identity's `EmailAccount`, or
            `SystemMailSettings` for Pincer's own mail. It sends as
            `from_addr`, else `username`.

    Raises:
        Exception: Whatever aiosmtplib raises when the send fails.
    """
    import aiosmtplib

    files = files or []
    from_ = account.from_addr or account.username
    port = account.smtp_port
    connect = partial(
        aiosmtplib.send,
        hostname=account.smtp_host,
        port=port,
        username=account.username,
        password=account.password.get_secret_value(),
        # 465 is implicit TLS and 587 requires STARTTLS; on any other port
        # (25, 2525, …) upgrade whenever the server offers it — an explicit
        # False would make aiosmtplib never upgrade, sending in clear text.
        use_tls=port == 465,
        start_tls=False if port == 465 else (True if port == 587 else None),
    )

    if files:
        # Base64-encoding and serialising up to 17 MB takes ~0.3 s: do it off the
        # event loop and hand aiosmtplib the bytes, with the envelope spelled out.
        raw = await asyncio.to_thread(
            lambda: build_smtp_message(from_, to, subject, body, cc, files).as_bytes(policy=_SMTP_7BIT)
        )
        recipients = [addr for _, addr in email.utils.getaddresses([to, cc]) if addr]
        await connect(raw, sender=email.utils.parseaddr(from_)[1], recipients=recipients)
    else:
        await connect(build_smtp_message(from_, to, subject, body, cc, []))


def _gmail() -> MailTransport | None:
    try:
        from pincer.integrations.google import get_google_factory
        from pincer.integrations.google.tools_gmail import google__send_message

        factory = get_google_factory()
    except Exception:
        # The google extra missing, or a broken [integrations.google] config: no Gmail.
        logger.debug("Google Workspace is not usable for sending", exc_info=True)
        return None
    if factory is None or "gmail" not in factory.auth.services:
        return None
    return MailTransport("Gmail", partial(google__send_message, factory))


def outgoing_mail(system: SystemMailSettings) -> MailTransport | None:
    """SMTP when `system.mail` is complete, else the Google Workspace integration's Gmail, else None."""
    if not system.missing():
        return MailTransport("SMTP", partial(send_smtp, account=system))
    return _gmail()
