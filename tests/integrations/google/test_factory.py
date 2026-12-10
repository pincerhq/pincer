"""
Tests for get_google_factory + register_all_tools — per-service enablement
driven by the scopes actually present in the cached token.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from pincer.integrations.google import get_google_factory, google_status, register_all_tools
from pincer.integrations.google.auth import ALL_SCOPES, SERVICE_SCOPES
from pincer.integrations.google.config import GoogleIntegrationConfig
from pincer.tools.registry import ToolRegistry

_CALENDAR = "https://www.googleapis.com/auth/calendar"
_NO_MEET = [s for s in ALL_SCOPES if "meetings.space" not in s]


def _write_files(oauth_dir, scopes, token_name="google_workspace_token.json"):
    (oauth_dir / "google_credentials.json").write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "test.apps.googleusercontent.com",
                    "client_secret": "secret",
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": ["http://localhost"],
                }
            }
        )
    )
    (oauth_dir / token_name).write_text(
        json.dumps(
            {
                "token": "ya29.fake",
                "refresh_token": "1//fake",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "test.apps.googleusercontent.com",
                "client_secret": "secret",
                "scopes": scopes,
                "expiry": "2099-01-01T00:00:00Z",
            }
        )
    )


@pytest.fixture
def env(tmp_path):
    """Point google_oauth_dir at tmp_path and let tests set the integration config."""
    settings = MagicMock()
    settings.google_oauth_dir.return_value = tmp_path
    cfg = GoogleIntegrationConfig()
    with (
        patch("pincer.config.get_settings_relaxed", return_value=settings),
        patch("pincer.integrations.google.config.load_config", side_effect=lambda: cfg),
    ):
        yield tmp_path, cfg


def _names(registry: ToolRegistry) -> set[str]:
    return {s["name"] for s in registry.get_schemas()}


def _service_tool_names(factory, service: str) -> set[str]:
    registry = ToolRegistry()
    register_all_tools(registry, factory, services=[service])
    return _names(registry)


def _registered(factory) -> set[str]:
    registry = ToolRegistry()
    register_all_tools(registry, factory)
    return _names(registry)


def test_legacy_calendar_only_token_registers_calendar_tools(env, caplog):
    oauth_dir, _ = env
    _write_files(oauth_dir, [_CALENDAR], token_name="google_token.json")

    with caplog.at_level(logging.WARNING, logger="pincer.integrations.google"):
        factory = get_google_factory()

    assert factory is not None
    assert factory.auth.services == ["calendar"]
    names = _registered(factory)
    assert names
    assert names == _service_tool_names(factory, "calendar")
    assert all(n.startswith("google__") for n in names)
    assert "gmail" in caplog.text and "meet" in caplog.text


def _partial_scope_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if "required scope(s)" in r.getMessage()]


def _partial_scope_levels(caplog) -> list[int]:
    return [r.levelno for r in _partial_scope_records(caplog)]


def test_partial_scope_warning_is_logged_once_per_token_state(env, caplog):
    """get_google_factory runs on every GET /api/integrations: a token missing a scope is one
    WARNING, then DEBUG — not one WARNING per dashboard poll."""
    oauth_dir, _ = env
    _write_files(oauth_dir, _NO_MEET)

    with caplog.at_level(logging.DEBUG, logger="pincer.integrations.google"):
        for _ in range(3):
            assert get_google_factory() is not None
    assert _partial_scope_levels(caplog) == [logging.WARNING, logging.DEBUG, logging.DEBUG]


def test_partial_scope_warning_rearms_when_the_scopes_change(env, caplog):
    """A token missing a different scope set is a new condition: WARNING again."""
    oauth_dir, _ = env
    _write_files(oauth_dir, _NO_MEET)
    get_google_factory()

    no_tasks = [s for s in ALL_SCOPES if s not in SERVICE_SCOPES["tasks"]]
    _write_files(oauth_dir, no_tasks)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="pincer.integrations.google"):
        get_google_factory()
        get_google_factory()
    assert _partial_scope_levels(caplog) == [logging.WARNING, logging.DEBUG]
    assert "tasks" in _partial_scope_records(caplog)[0].getMessage()


def test_partial_scope_warning_rearms_after_a_re_auth_missing_the_same_scopes(env, caplog):
    """A re-auth (a new grant at the same path) that misses the same scopes again is when the user
    most needs the warning: WARNING again, though the missing set is unchanged."""
    oauth_dir, _ = env
    _write_files(oauth_dir, _NO_MEET)
    get_google_factory()

    token = oauth_dir / "google_workspace_token.json"
    data = json.loads(token.read_text())
    data["refresh_token"] = "1//re-authed"
    token.write_text(json.dumps(data))
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="pincer.integrations.google"):
        get_google_factory()
        get_google_factory()
    assert _partial_scope_levels(caplog) == [logging.WARNING, logging.DEBUG]


def test_partial_scope_warning_is_not_rearmed_by_an_access_token_refresh(env, caplog):
    """A refresh rewrites the access token in the file but keeps the grant: still the same state."""
    oauth_dir, _ = env
    _write_files(oauth_dir, _NO_MEET)
    get_google_factory()

    token = oauth_dir / "google_workspace_token.json"
    data = json.loads(token.read_text())
    data["token"] = "ya29.refreshed"
    data["expiry"] = "2099-02-01T00:00:00Z"
    token.write_text(json.dumps(data))
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="pincer.integrations.google"):
        get_google_factory()
    assert _partial_scope_levels(caplog) == [logging.DEBUG]


def test_partial_scope_warning_rearms_after_a_full_token(env, caplog):
    """A full token clears the condition: when the token loses a scope again, WARNING again."""
    oauth_dir, _ = env
    _write_files(oauth_dir, _NO_MEET)
    get_google_factory()
    _write_files(oauth_dir, ALL_SCOPES)
    get_google_factory()

    _write_files(oauth_dir, _NO_MEET)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="pincer.integrations.google"):
        get_google_factory()
    assert _partial_scope_levels(caplog) == [logging.WARNING]


def test_token_missing_meet_registers_everything_but_meet(env):
    oauth_dir, _ = env
    _write_files(oauth_dir, _NO_MEET)

    factory = get_google_factory()

    assert factory is not None
    assert "meet" not in factory.auth.services
    names = _registered(factory)
    meet = _service_tool_names(factory, "meet")
    assert meet
    assert not names & meet
    for svc in ("gmail", "calendar", "drive", "docs", "sheets", "slides", "tasks", "contacts"):
        assert _service_tool_names(factory, svc) <= names


def test_get_credentials_does_not_raise_for_skipped_services(env):
    oauth_dir, _ = env
    _write_files(oauth_dir, [_CALENDAR], token_name="google_token.json")
    factory = get_google_factory()
    assert factory is not None
    assert factory.auth.missing_scopes() == []


def test_full_token_registers_every_tool(env):
    oauth_dir, _ = env
    _write_files(oauth_dir, ALL_SCOPES)
    factory = get_google_factory()
    assert factory is not None
    assert len(_registered(factory)) == 113


def test_services_config_respected(env):
    oauth_dir, cfg = env
    _write_files(oauth_dir, ALL_SCOPES)
    cfg.services = ["gmail", "drive"]

    factory = get_google_factory()

    assert factory is not None
    assert factory.auth.services == ["gmail", "drive"]
    assert _registered(factory) == _service_tool_names(factory, "gmail") | _service_tool_names(factory, "drive")


def test_disabled_in_config_returns_none(env):
    oauth_dir, cfg = env
    _write_files(oauth_dir, ALL_SCOPES)
    cfg.enabled = False
    assert get_google_factory() is None
    assert google_status()["status"] == "disabled"


def test_token_covering_no_configured_service_returns_none(env):
    oauth_dir, cfg = env
    _write_files(oauth_dir, [_CALENDAR])
    cfg.services = ["gmail"]
    assert get_google_factory() is None
    assert google_status()["status"] == "disabled"


# ── One shared factory per token state ────────────────────────────────────────


def _rewrite_token(oauth_dir, **changes):
    token = oauth_dir / "google_workspace_token.json"
    token.write_text(json.dumps({**json.loads(token.read_text()), **changes}))


def test_factory_is_shared_while_the_token_state_is_unchanged(env, caplog):
    """Tools, readers and GET /api/integrations all call get_google_factory: one instance for all,
    and "token loaded" is logged once, not on every call."""
    oauth_dir, _ = env
    _write_files(oauth_dir, ALL_SCOPES)
    with caplog.at_level(logging.INFO, logger="pincer.integrations.google"):
        first = get_google_factory()
        second = get_google_factory()
    assert first is not None
    assert second is first
    assert [r.getMessage() for r in caplog.records].count(
        f"Google Workspace token loaded from {oauth_dir / 'google_workspace_token.json'}"
    ) == 1


def test_an_access_token_refresh_keeps_the_shared_factory(env):
    oauth_dir, _ = env
    _write_files(oauth_dir, ALL_SCOPES)
    first = get_google_factory()
    _rewrite_token(oauth_dir, token="ya29.refreshed", expiry="2099-02-01T00:00:00Z")
    assert get_google_factory() is first


def test_a_re_auth_builds_a_new_factory(env):
    """A new grant (pincer google setup) is picked up by the next caller."""
    oauth_dir, _ = env
    _write_files(oauth_dir, ALL_SCOPES)
    first = get_google_factory()
    _rewrite_token(oauth_dir, refresh_token="1//re-authed")
    second = get_google_factory()
    assert second is not None and second is not first


def test_changed_services_build_a_new_factory(env):
    oauth_dir, cfg = env
    _write_files(oauth_dir, ALL_SCOPES)
    first = get_google_factory()
    cfg.services = ["calendar"]
    second = get_google_factory()
    assert second is not None and second is not first
    assert second.auth.services == ["calendar"]


def test_a_token_granting_no_service_drops_the_shared_factory(env):
    """A token that loses every scope is None, like the switch turned off; the token granting them
    again builds a fresh factory, even with the same grant and client as the dropped one."""
    oauth_dir, _ = env
    _write_files(oauth_dir, ALL_SCOPES)
    first = get_google_factory()
    assert first is not None

    _write_files(oauth_dir, ["openid"])  # same refresh token and client, no configured service granted
    assert get_google_factory() is None

    _write_files(oauth_dir, ALL_SCOPES)
    second = get_google_factory()
    assert second is not None and second is not first


def test_a_rotated_client_secret_in_the_token_file_builds_a_new_factory(env):
    oauth_dir, _ = env
    _write_files(oauth_dir, ALL_SCOPES)
    first = get_google_factory()
    _rewrite_token(oauth_dir, client_secret="rotated")
    second = get_google_factory()
    assert second is not None and second is not first


def test_a_rotated_client_file_secret_reaches_an_env_token_without_its_own(env):
    """An env token lacking client_secret takes it from google_credentials.json on each resolve:
    rotating that file must reach later callers, not stay behind in the shared factory."""
    from pincer.config import get_settings_relaxed
    from pincer.integrations.google.token_source import decode_json_blob, encode_json_blob

    oauth_dir, _ = env
    _write_files(oauth_dir, ALL_SCOPES)
    (oauth_dir / "google_workspace_token.json").unlink()
    token = decode_json_blob(_env_token(ALL_SCOPES))
    del token["client_secret"]
    get_settings_relaxed().google_token_json = SecretStr(encode_json_blob(token))
    first = get_google_factory()
    assert first is not None and first.auth.get_credentials().client_secret == "secret"

    client_file = oauth_dir / "google_credentials.json"
    client = json.loads(client_file.read_text())
    client["installed"]["client_secret"] = "rotated"
    client_file.write_text(json.dumps(client))
    second = get_google_factory()

    assert second is not None and second is not first
    assert second.auth.get_credentials().client_secret == "rotated"


def test_switching_off_drops_the_shared_factory(env):
    """Off is None every call; back on is a fresh factory, not the one from before the switch."""
    oauth_dir, cfg = env
    _write_files(oauth_dir, ALL_SCOPES)
    first = get_google_factory()
    cfg.enabled = False
    assert get_google_factory() is None
    cfg.enabled = True
    second = get_google_factory()
    assert second is not None and second is not first


def test_google_status_partial_lists_missing_scopes(env):
    oauth_dir, _ = env
    _write_files(oauth_dir, _NO_MEET)
    status = google_status()
    assert status["status"] == "partial"
    assert status["missing_scopes"] == SERVICE_SCOPES["meet"]
    assert "meet" not in status["enabled_services"]


def test_google_status_active_with_full_token(env):
    oauth_dir, _ = env
    _write_files(oauth_dir, ALL_SCOPES)
    status = google_status()
    assert status == {
        "status": "active",
        "enabled_services": list(SERVICE_SCOPES),
        "missing_scopes": [],
        "source": "file",
        "client_source": "token",
    }


# ── PINCER_GOOGLE_TOKEN_JSON ──────────────────────────────────────────────────


def _env_token(scopes):
    from pincer.integrations.google.token_source import encode_json_blob

    return encode_json_blob(
        {
            "token": "ya29.fake",
            "refresh_token": "1//fake",
            "token_uri": "https://oauth2.googleapis.com/token",
            "client_id": "test.apps.googleusercontent.com",
            "client_secret": "secret",
            "scopes": scopes,
            "expiry": "2099-01-01T00:00:00Z",
        }
    )


def _set_env_token(scopes):
    from pincer.config import get_settings_relaxed

    get_settings_relaxed().google_token_json = SecretStr(_env_token(scopes))


def test_env_token_without_any_files_returns_factory(env):
    _set_env_token(ALL_SCOPES)
    factory = get_google_factory()
    assert factory is not None
    assert factory.auth.source == "env"
    assert len(_registered(factory)) == 113


def test_env_token_takes_precedence_over_files(env):
    oauth_dir, _ = env
    _write_files(oauth_dir, ALL_SCOPES)
    _set_env_token([_CALENDAR])

    factory = get_google_factory()

    assert factory is not None
    assert factory.auth.source == "env"
    assert factory.auth.services == ["calendar"]


def test_env_token_calendar_only_is_partial(env):
    _set_env_token([_CALENDAR])
    status = google_status()
    assert status["status"] == "partial"
    assert status["source"] == "env"
    assert status["enabled_services"] == ["calendar"]


def test_token_file_without_credentials_file_works(env):
    """`pincer google setup` with PINCER_GOOGLE_CREDENTIALS_JSON writes only the token file."""
    oauth_dir, _ = env
    _write_files(oauth_dir, ALL_SCOPES)
    (oauth_dir / "google_credentials.json").unlink()

    factory = get_google_factory()

    assert factory is not None
    assert factory.auth.source == "file"
    assert factory.auth.get_credentials().token == "ya29.fake"


# ── Refresh must not narrow the token's scopes ────────────────────────────────


def test_refresh_with_subset_services_keeps_granted_scopes(env):
    oauth_dir, cfg = env
    _write_files(oauth_dir, ALL_SCOPES)
    token_path = oauth_dir / "google_workspace_token.json"
    data = json.loads(token_path.read_text())
    data["expiry"] = "2000-01-01T00:00:00Z"
    token_path.write_text(json.dumps(data))
    cfg.services = ["gmail"]

    factory = get_google_factory()
    assert factory is not None

    def _refresh(self, request):
        self.token = "ya29.refreshed"
        self.expiry = None

    with (
        patch("google.oauth2.credentials.Credentials.refresh", _refresh),
        patch("google.auth.transport.requests.Request"),
    ):
        factory.auth.get_credentials()

    saved = json.loads(token_path.read_text())
    assert saved["token"] == "ya29.refreshed"
    assert saved["scopes"] == ALL_SCOPES

    cfg.services = list(SERVICE_SCOPES)  # user widens the config later
    assert google_status()["status"] == "active"


def test_refresh_of_scopeless_token_keeps_all_services_granted(env):
    """Calendar-only GoogleAuth (as calendar_* uses) refreshing a token with no `scopes` field."""
    from pincer.integrations.google.auth import GoogleAuth

    oauth_dir, _ = env
    _write_files(oauth_dir, ALL_SCOPES)
    token_path = oauth_dir / "google_workspace_token.json"
    data = json.loads(token_path.read_text())
    del data["scopes"]
    data["expiry"] = "2000-01-01T00:00:00Z"
    token_path.write_text(json.dumps(data))

    auth = GoogleAuth(token_path=str(token_path), services=["calendar"])
    assert auth.granted_services() == list(SERVICE_SCOPES)

    def _refresh(self, request):
        self.token = "ya29.refreshed"
        self.expiry = None

    with (
        patch("google.oauth2.credentials.Credentials.refresh", _refresh),
        patch("google.auth.transport.requests.Request"),
    ):
        auth.get_credentials()

    saved = json.loads(token_path.read_text())
    assert saved["token"] == "ya29.refreshed"
    assert "scopes" not in saved
    assert GoogleAuth(token_path=str(token_path)).granted_services() == list(SERVICE_SCOPES)


# ── Standalone MCP server ─────────────────────────────────────────────────────


def test_server_auth_limited_to_granted_services(env):
    from pincer.integrations.google.server import _build_server, _resolve_server_auth

    oauth_dir, _ = env
    _write_files(oauth_dir, [_CALENDAR], token_name="google_token.json")

    auth = _resolve_server_auth()
    assert auth.services == ["calendar"]
    assert auth.missing_scopes() == []

    fmcp = _build_server(auth)
    names = {t.name for t in fmcp._tool_manager.list_tools()}
    assert names
    assert all(n.startswith("google__") for n in names)
    assert "google__send_email" not in names


def test_server_auth_exits_without_token(env, capsys):
    from pincer.integrations.google.server import _resolve_server_auth

    with pytest.raises(SystemExit) as exc:
        _resolve_server_auth()
    assert exc.value.code == 1
    assert "pincer google setup" in capsys.readouterr().err


@pytest.fixture
def served_on():
    """A real MCPServer for the server module to serve; only uvicorn is faked.

    Yields a function returning ``(route paths, uvicorn host, uvicorn port)`` of
    what was served, so a wrong keyword for the real SDK fails here.
    """
    from unittest.mock import AsyncMock

    pytest.importorskip("mcp")
    from mcp.server.mcpserver import MCPServer

    uvicorn_config = MagicMock()
    uvicorn_server = MagicMock()
    uvicorn_server.return_value.serve = AsyncMock()
    with (
        patch("pincer.integrations.google.server._build_server", return_value=MCPServer("t")),
        patch("uvicorn.Config", uvicorn_config),
        patch("uvicorn.Server", uvicorn_server),
    ):

        def _served() -> tuple[set[str], str, int]:
            uvicorn_server.return_value.serve.assert_awaited_once()
            app = uvicorn_config.call_args.args[0]
            kwargs = uvicorn_config.call_args.kwargs
            return {getattr(route, "path", "") for route in app.routes}, kwargs["host"], kwargs["port"]

        yield _served


@pytest.mark.asyncio
async def test_workspace_server_serves_on_its_configured_host_port_and_path(served_on):
    import asyncio

    from pincer.integrations.google.server import GoogleWorkspaceMCPServer

    srv = GoogleWorkspaceMCPServer(MagicMock(), host="127.0.0.2", port=18901, path="/gws/mcp")
    await srv.start()
    await asyncio.sleep(0)  # let the serve task run
    await srv.stop()

    routes, host, port = served_on()
    assert "/gws/mcp" in routes
    assert (host, port) == ("127.0.0.2", 18901)


def test_server_main_http_mode_serves_on_the_cli_host_port_and_path(served_on, monkeypatch):
    from pincer.integrations.google import server

    monkeypatch.setattr(server, "_resolve_server_auth", MagicMock())
    monkeypatch.setattr("sys.argv", ["server", "http", "--host", "0.0.0.0", "--port", "18902", "--path", "/g/mcp"])

    server.main()

    routes, host, port = served_on()
    assert "/g/mcp" in routes
    assert (host, port) == ("0.0.0.0", 18902)


# ── Re-auth hints ─────────────────────────────────────────────────────────────


def test_legacy_token_hint_does_not_say_delete(tmp_path):
    from pincer.integrations.google.auth import GoogleAuth

    hint = GoogleAuth(token_path=str(tmp_path / "google_token.json"))._reauth_hint()
    assert "Delete" not in hint
    assert "keep google_token.json" in hint


async def test_each_request_gets_its_own_http_connection():
    """The shared factory's services run requests from several worker threads at once (tools,
    reminders, briefing, MCP alias); httplib2.Http is not thread-safe, so no two requests share one."""
    from google.oauth2.credentials import Credentials

    from pincer.integrations.google.service_factory import GoogleServiceFactory

    auth = MagicMock()
    auth.get_credentials.return_value = Credentials(token="ya29.fake")
    svc = await GoogleServiceFactory(auth).get("calendar")

    first = svc.calendars().get(calendarId="primary")
    second = svc.calendars().get(calendarId="primary")

    assert first.http is not second.http
    assert first.http.http is not second.http.http  # the underlying httplib2.Http
    assert first.http.credentials is second.http.credentials  # one token, refreshed once


async def test_each_request_connection_has_the_google_client_defaults():
    """Per-request connections come from build_http: a timeout (a stalled Google call cannot block
    its worker thread forever) and no 308 redirects (resumable Drive/Gmail uploads answer 308)."""
    from google.oauth2.credentials import Credentials
    from googleapiclient.http import DEFAULT_HTTP_TIMEOUT_SEC

    from pincer.integrations.google.service_factory import GoogleServiceFactory

    auth = MagicMock()
    auth.get_credentials.return_value = Credentials(token="ya29.fake")
    svc = await GoogleServiceFactory(auth).get("calendar")

    http = svc.calendars().get(calendarId="primary").http.http
    assert http.timeout == DEFAULT_HTTP_TIMEOUT_SEC
    assert 308 not in http.redirect_codes
