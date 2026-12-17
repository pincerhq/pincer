"""Outgoing mail outside the agent loop (see `pincer.services.mail.mail`)."""

from __future__ import annotations

from pincer.services.mail.mail import (
    MailTransport,
    SmtpAccount,
    build_smtp_message,
    outgoing_mail,
    send_smtp,
    single_address,
    smtp_env,
    smtp_missing,
    system_mail,
)
from pincer.services.mail.settings import SMTP_FIELDS, SystemMailSettings

__all__ = [
    "SMTP_FIELDS",
    "MailTransport",
    "SmtpAccount",
    "SystemMailSettings",
    "build_smtp_message",
    "outgoing_mail",
    "send_smtp",
    "single_address",
    "smtp_env",
    "smtp_missing",
    "system_mail",
]
