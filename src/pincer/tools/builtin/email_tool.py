"""Moved to `pincer.tools.builtin.email_tools`; this module only re-exports it.

Pincer's own callers (`pincer.scheduler.triggers`, `pincer.scheduler.proactive`)
import from `pincer.tools.builtin.email_tools`; `pincer.observability.alerts`
no longer uses the email tools (alert emails go through `system.mail`).

TODO: delete this shim once code outside Pincer (skills, plugins, scripts)
no longer imports `pincer.tools.builtin.email_tool`.
"""

from __future__ import annotations

from pincer.tools.builtin.email_tools import (
    EmailAccount,
    EmailSettings,
    email_check,
    email_empty_folder,
    email_list_folders,
    email_mark,
    email_move,
    email_read,
    email_search,
    email_send,
    email_trash,
)

__all__ = [
    "EmailAccount",
    "EmailSettings",
    "email_check",
    "email_empty_folder",
    "email_list_folders",
    "email_mark",
    "email_move",
    "email_read",
    "email_search",
    "email_send",
    "email_trash",
]
