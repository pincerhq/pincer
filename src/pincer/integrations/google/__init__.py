"""
Google Workspace integration for Pincer.

Provides up to 112 tools across Gmail, Calendar, Drive, Docs, Sheets, Slides,
Tasks, Contacts, and Meet using Google's official Python client libraries.

Quick start::

    from pincer.integrations.google import get_google_factory, register_all_tools
    from pincer.tools.registry import ToolRegistry

    factory = get_google_factory()   # None if not configured / no scopes granted
    if factory:
        registry = ToolRegistry()
        register_all_tools(registry, factory)

Setup::

    pincer google setup   # one-time OAuth consent flow
"""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING, Any, NamedTuple

from pincer.core.log_once import LogOnce

if TYPE_CHECKING:
    from pincer.integrations.google.auth import GoogleAuth
    from pincer.integrations.google.service_factory import GoogleServiceFactory
    from pincer.tools.registry import ToolRegistry

_log = logging.getLogger(__name__)

# get_google_factory runs on every GET /api/integrations: the partial-scope warning is logged
# once per token state (WARNING, then DEBUG). Not LogOncePerKey: a state must warn again after
# the token was full (or gone) in between, so the warning is re-armed whenever the state changes.
_PARTIAL_SCOPE_LOG = LogOnce(_log)
_partial_scope_state: _ScopeState | None = None


class _TokenIdentity(NamedTuple):
    """Which grant a token is: where it comes from and its fingerprint (see
    ``GoogleAuth.token_fingerprint``: a re-auth changes it, an access-token refresh does not)."""

    source: str
    token_path: str
    token_fingerprint: str


def _token_identity(auth: GoogleAuth) -> _TokenIdentity:
    return _TokenIdentity(auth.source, str(auth.token_path), auth.token_fingerprint())


class _ScopeState(NamedTuple):
    """The token state a partial-scope warning was logged for."""

    token: _TokenIdentity
    skipped: tuple[str, ...]


class _FactoryKey(NamedTuple):
    """The token state a shared factory was built for: a new state gets a new factory."""

    token: _TokenIdentity
    client: str  # GoogleAuth.client_fingerprint: a rotated client secret needs a new GoogleAuth
    services: tuple[str, ...]


# One factory per token state, shared by every caller of get_google_factory in this process
# (the tools, the reminder and briefing readers, the MCP calendar alias, Gmail send): one
# GoogleAuth, one service cache and one calendar-zone cache (resolver_for is keyed by factory)
# instead of one per caller. Locked, unlike _partial_scope_state: two threads racing past an empty
# slot would hand out two factories, while a race on the warning state at worst logs once more.
_shared_lock = threading.Lock()
_shared: tuple[_FactoryKey, GoogleServiceFactory] | None = None


def reset_shared_factory() -> None:
    """Forget the shared factory: the next get_google_factory builds a new one (used by tests)."""
    global _shared
    with _shared_lock:
        _shared = None


def reset_partial_scope_warning() -> None:
    """Forget the token state the partial-scope warning was logged for: the next partial token
    warns at WARNING again, as in a fresh process (used by tests)."""
    global _partial_scope_state
    _PARTIAL_SCOPE_LOG.clear()
    _partial_scope_state = None


def _scope_state(resolved: tuple[GoogleAuth, list[str], list[str]] | None) -> _ScopeState | None:
    """The partial-scope state of a ``_resolve_auth`` result; None when no service is skipped."""
    if resolved is None or not resolved[1]:
        return None
    auth, skipped, _missing = resolved
    return _ScopeState(_token_identity(auth), tuple(skipped))


def _note_partial_scope_state(state: _ScopeState | None) -> None:
    """Re-arm the partial-scope warning when the token state differs from the one last seen."""
    global _partial_scope_state
    if state != _partial_scope_state:
        _PARTIAL_SCOPE_LOG.clear()
        _partial_scope_state = state


def _resolve_auth(settings: Any = None) -> tuple[GoogleAuth, list[str], list[str]] | None:
    """Build a GoogleAuth limited to the services the cached token covers.

    Returns ``(auth, skipped_services, missing_scopes)``, or None when the
    integration is disabled in config or no token is configured (neither
    ``PINCER_GOOGLE_TOKEN_JSON`` nor the credential/token files).
    ``auth.services`` may be empty when the token covers none of the
    configured services.
    """
    from pincer.config import get_settings_relaxed
    from pincer.integrations.google import config
    from pincer.integrations.google.auth import SERVICE_SCOPES, GoogleAuth
    from pincer.integrations.google.token_source import locate_token

    cfg = config.load_config()
    if not cfg.enabled:
        return None
    unknown = [s for s in cfg.services if s not in SERVICE_SCOPES]
    if unknown:
        _log.warning("Ignoring unknown [integrations.google] services: %s", unknown)
    configured = [s for s in cfg.services if s in SERVICE_SCOPES]

    location = locate_token(settings if settings is not None else get_settings_relaxed())
    if location is None:
        return None

    probe = GoogleAuth(**location, services=configured)
    granted = probe.granted_services()
    services = [s for s in configured if s in granted]
    skipped = [s for s in configured if s not in granted]
    auth = GoogleAuth(**location, services=services)
    return auth, skipped, probe.missing_scopes()


def google_status(settings: Any = None) -> dict[str, Any]:
    """Summarise the integration state for the UI/API (the token is looked up via ``settings``,
    default: the process settings).

    ``status`` is ``active`` (every configured service enabled), ``partial``
    (the token lacks scopes for some services) or ``disabled``. ``source`` is
    where the token comes from (``env`` / ``file``), ``client_source`` where its
    OAuth client comes from (``token`` / ``file:<path>`` / ``env``).
    """
    resolved = _resolve_auth(settings)
    if resolved is None:
        return {
            "status": "disabled",
            "enabled_services": [],
            "missing_scopes": [],
            "source": None,
            "client_source": None,
        }
    auth, skipped, missing = resolved
    if not auth.services:
        status = "disabled"
    elif skipped:
        status = "partial"
    else:
        status = "active"
    return {
        "status": status,
        "enabled_services": auth.services,
        "missing_scopes": missing,
        "source": auth.source,
        "client_source": auth.client_source,
    }


def get_google_factory() -> GoogleServiceFactory | None:
    """Return a GoogleServiceFactory for the services the token covers, else None.

    Performs an eager scope check so a stale token is surfaced at startup
    (with a clear warning) rather than mid-conversation when a tool is invoked.
    Services whose scopes are missing are skipped; the rest stay enabled.

    The switch and the token file are re-read on every call (that is what keeps the switch
    live), but the factory is shared within the process: while the token state (source, path,
    grant, OAuth client, services) is unchanged every caller gets the same instance, so the tools, the
    background calendar readers, the MCP alias and Gmail send share one ``GoogleAuth`` (one
    credentials load and refresh), one service cache and one zone cache. "Token loaded" is
    logged once per state, not per call.

    A changed state (re-auth, rotated client secret, other services) builds a new factory for later callers; callers
    that already hold the old one (the registered tools, readers that resolved at startup) keep
    it until a restart, as before. A disabled integration returns None and drops the shared
    factory. Another process (``pincer mcp serve``, the standalone server) has its own.
    """
    resolved = _resolve_auth()
    _note_partial_scope_state(_scope_state(resolved))
    if resolved is None:
        reset_shared_factory()
        return None
    auth, skipped, missing = resolved

    if skipped:
        _PARTIAL_SCOPE_LOG.log(
            "Google Workspace token is missing %d required scope(s) — "
            "%s tools disabled until you re-authenticate.\n"
            "  Missing: %s\n"
            "  Fix: run  %s",
            len(missing),
            ", ".join(skipped),
            missing,
            "pincer google setup --print-env  and update PINCER_GOOGLE_TOKEN_JSON"
            if auth.source == "env"
            else "pincer google setup",
        )
    if not auth.services:
        reset_shared_factory()
        return None
    return _shared_factory(auth)


def _shared_factory(auth: GoogleAuth) -> GoogleServiceFactory:
    """The process's factory for ``auth``'s token state, built (and logged) on the first call."""
    from pincer.integrations.google.service_factory import GoogleServiceFactory

    global _shared
    key = _FactoryKey(_token_identity(auth), auth.client_fingerprint(), tuple(auth.services))
    with _shared_lock:
        if _shared is not None and _shared[0] == key:
            return _shared[1]
        factory = GoogleServiceFactory(auth)
        _shared = (key, factory)
    _log.info(
        "Google Workspace token loaded from %s",
        "PINCER_GOOGLE_TOKEN_JSON" if auth.source == "env" else auth.token_path,
    )
    return factory


# The tools a service's other tools need to work on something that already exists: with tool selection on,
# a turn that gets any tool of the service gets these too (issue #490: create_doc without get_doc_content).
# Docs finds its document on Drive, so it brings Drive search as well (a companion not registered is skipped).
COMPANION_TOOLS: dict[str, tuple[str, ...]] = {
    "docs": (
        "google__get_doc_content",
        "google__get_doc_structure",
        "google__insert_text",
        "google__replace_text",
        "google__search_drive_files",
        "google__list_recent_files",
    ),
    "drive": (
        "google__search_drive_files",
        "google__list_recent_files",
        "google__get_file_metadata",
    ),
}


def register_all_tools(
    registry: ToolRegistry,
    factory: GoogleServiceFactory,
    services: list[str] | None = None,
) -> int:
    """Register Google Workspace tools in *registry*. Returns count.

    Only *services* are registered (default: ``factory.auth.services``);
    with every service enabled that is all 112 tools.
    """
    from pincer.integrations.google.tools_calendar import register_calendar_tools
    from pincer.integrations.google.tools_contacts import register_contacts_tools
    from pincer.integrations.google.tools_docs import register_docs_tools
    from pincer.integrations.google.tools_drive import register_drive_tools
    from pincer.integrations.google.tools_gmail import register_gmail_tools
    from pincer.integrations.google.tools_meet import register_meet_tools
    from pincer.integrations.google.tools_sheets import register_sheets_tools
    from pincer.integrations.google.tools_slides import register_slides_tools
    from pincer.integrations.google.tools_tasks import register_tasks_tools

    registrars = {
        "gmail": register_gmail_tools,
        "calendar": register_calendar_tools,
        "drive": register_drive_tools,
        "docs": register_docs_tools,
        "sheets": register_sheets_tools,
        "slides": register_slides_tools,
        "tasks": register_tasks_tools,
        "contacts": register_contacts_tools,
        "meet": register_meet_tools,  # covers both the meet and meet_beta APIs
    }

    if services is None:
        services = factory.auth.services
    count = 0
    for name, register in registrars.items():
        if name in services:
            before = set(registry.list_tools())
            count += register(registry, factory)
            if name in COMPANION_TOOLS:
                added = [n for n in registry.list_tools() if n not in before]
                registry.add_companions(added, COMPANION_TOOLS[name])
    return count


__all__ = ["COMPANION_TOOLS", "get_google_factory", "google_status", "register_all_tools"]
