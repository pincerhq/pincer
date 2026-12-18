"""The built-in email tools: IMAP and SMTP on each identity's own mailbox."""

from __future__ import annotations

from pincer.tools.builtin.email_tools.settings import EmailAccount, EmailSettings
from pincer.tools.builtin.email_tools.tools import (
    account_for,
    email_check,
    email_empty_folder,
    email_list_folders,
    email_mark,
    email_move,
    email_read,
    email_search,
    email_send,
    email_trash,
    system_account,
    warn_if_system_mailbox_on,
)

__all__ = [
    "EmailAccount",
    "EmailSettings",
    "account_for",
    "email_check",
    "email_empty_folder",
    "email_list_folders",
    "email_mark",
    "email_move",
    "email_read",
    "email_search",
    "email_send",
    "email_trash",
    "system_account",
    "warn_if_system_mailbox_on",
]
