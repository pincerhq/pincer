"""Outgoing mail outside the agent loop: SMTP from the env, else Gmail.

The `email_send` tool sends through `send_smtp`; `pincer identity` asks
`outgoing_mail` for whichever way to send is configured.
"""

from __future__ import annotations

import asyncio
import email.policy
import email.utils
import logging
from dataclasses import dataclass
from email.message import EmailMessage
from functools import partial
from typing import TYPE_CHECKING, Literal

from pydantic import SecretStr

from pincer.tools.attachments import Attachment, attachment_part

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pincer.config import Settings

logger = logging.getLogger(__name__)

# The settings SMTP sending needs; each is set by its env variable (smtp_env).
SMTP_FIELDS = ("email_smtp_host", "email_username", "email_password")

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
    """The env variable that sets a settings field, e.g. PINCER_EMAIL_SMTP_HOST."""
    from pincer.config import Settings

    return f"{Settings.model_config.get('env_prefix', '')}{field}".upper()


def smtp_missing(settings: Settings) -> list[str]:
    """The SMTP env variables that are not set; empty when SMTP is configured."""
    missing = []
    for field in SMTP_FIELDS:
        value = getattr(settings, field)
        if not (value.get_secret_value() if isinstance(value, SecretStr) else value):
            missing.append(smtp_env(field))
    return missing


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
    settings: Settings,
) -> None:
    """Send one email through the SMTP server `settings` configures.

    Raises:
        Exception: Whatever aiosmtplib raises when the send fails.
    """
    import aiosmtplib

    files = files or []
    from_ = settings.email_from or settings.email_username
    port = settings.email_smtp_port
    connect = partial(
        aiosmtplib.send,
        hostname=settings.email_smtp_host,
        port=port,
        username=settings.email_username,
        password=settings.email_password.get_secret_value(),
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


def outgoing_mail(settings: Settings) -> MailTransport | None:
    """SMTP when the env configures it, else the Google Workspace integration's Gmail, else None."""
    if not smtp_missing(settings):
        return MailTransport("SMTP", partial(send_smtp, settings=settings))
    return _gmail()
