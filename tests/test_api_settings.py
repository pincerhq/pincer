"""Settings API: `/api/settings/app/…` for admins, `/api/me/settings/…` for
the caller, `/api/settings/schema`. Runs with real authentication."""

from __future__ import annotations

import base64
import json
import os
from typing import TYPE_CHECKING, Annotated

import pytest
from pydantic import SecretStr

from pincer.config import get_settings_relaxed
from pincer.config.runtime import APP, USER, AppOnly, Collection, RuntimeEntry, RuntimeSettings
from pincer.config.runtime.registry import override_registry

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.conftest import AuthedApp


class Account(RuntimeEntry, scopes={USER}):
    host: str = ""
    username: str = ""
    password: SecretStr = SecretStr("")

    def missing(self) -> list[str]:
        needed = [name for name in ("host", "username") if not getattr(self, name)]
        return needed + ([] if self.password.get_secret_value() else ["password"])


class Mail(RuntimeSettings, namespace="tools.mailapi", scopes={APP, USER}):
    host: Annotated[str, AppOnly] = ""
    signature: str = ""
    accounts: Annotated[dict[str, Account], Collection(ids={"primary"}, max_entries=1)] = {}

    def missing(self) -> list[str]:
        return [] if self.signature else ["signature"]


@pytest.fixture
def api(authed_app: AuthedApp, monkeypatch: pytest.MonkeyPatch) -> Iterator[AuthedApp]:
    monkeypatch.setenv("PINCER_SETTINGS_ENCRYPTION_KEY", base64.urlsafe_b64encode(os.urandom(32)).decode())
    get_settings_relaxed.cache_clear()
    with override_registry([Mail]):
        yield authed_app


def _make_admin(api: AuthedApp) -> None:
    api.run(lambda: api.identities.update_profile(api.user_id, {"is_admin": True}))


def test_app_settings_need_an_admin(api: AuthedApp) -> None:
    for method in ("get", "patch"):
        kwargs = {"json": {"host": "x"}} if method == "patch" else {}
        response = getattr(api.client, method)("/api/settings/app/tools.mailapi", headers=api.jwt_headers, **kwargs)
        assert response.status_code == 403
    assert api.client.get("/api/settings/schema?scope=app", headers=api.jwt_headers).status_code == 403
    assert api.client.get("/api/settings/app/tools.mailapi").status_code == 401


def test_an_admins_api_key_cannot_administer_settings(api: AuthedApp) -> None:
    _make_admin(api)
    assert api.client.get("/api/settings/app/tools.mailapi", headers=api.jwt_headers).status_code == 200
    for method in ("get", "patch"):
        kwargs = {"json": {"host": "x"}} if method == "patch" else {}
        response = getattr(api.client, method)("/api/settings/app/tools.mailapi", headers=api.api_key_headers, **kwargs)
        assert response.status_code == 403
    assert api.client.get("/api/settings/schema?scope=app", headers=api.api_key_headers).status_code == 403
    # Its own settings stay reachable with the key.
    assert api.client.get("/api/me/settings/tools.mailapi", headers=api.api_key_headers).status_code == 200


def test_each_view_shows_only_the_fields_its_scope_may_set(api: AuthedApp) -> None:
    """The user view hides app-only fields (their values and env sources), as
    `schema(scope=user)` does; what is missing is still reported in full."""
    _make_admin(api)
    api.client.patch("/api/settings/app/tools.mailapi", json={"host": "mail.internal"}, headers=api.jwt_headers)

    mine = api.client.get("/api/me/settings/tools.mailapi", headers=api.jwt_headers).json()
    assert "host" not in mine["values"]
    assert "signature" in mine["values"]
    assert mine["missing"] == ["signature"]

    app = api.client.get("/api/settings/app/tools.mailapi", headers=api.jwt_headers).json()
    assert app["values"]["host"] == {"value": "mail.internal", "source": "app"}
    assert "accounts" not in app["values"]  # its fields are user-only


def test_an_admin_changes_app_settings(api: AuthedApp) -> None:
    _make_admin(api)
    response = api.client.patch(
        "/api/settings/app/tools.mailapi", json={"host": "mail.example.com"}, headers=api.jwt_headers
    )
    assert response.status_code == 200
    body = response.json()
    assert body["namespace"] == "tools.mailapi"
    assert body["values"]["host"] == {"value": "mail.example.com", "source": "app"}
    # The app view and the user view report what is missing by the same rule.
    assert body["missing"] == ["signature"]

    mine = api.client.patch(
        "/api/me/settings/tools.mailapi", json={"accounts": {"primary": {"username": "a"}}}, headers=api.jwt_headers
    ).json()
    assert mine["values"]["accounts"]["primary"]["host"] == {"value": "mail.example.com", "source": "app"}

    reset = api.client.patch("/api/settings/app/tools.mailapi", json={"host": None}, headers=api.jwt_headers)
    assert reset.json()["values"]["host"]["source"] == "default"


def test_my_settings_round_trip_and_hide_secrets(api: AuthedApp) -> None:
    empty = api.client.get("/api/me/settings/tools.mailapi", headers=api.jwt_headers).json()
    # No account yet: the tools that need one take the entry model, which says what it lacks.
    assert empty["missing"] == ["signature"]
    assert empty["values"]["accounts"] == {}

    response = api.client.patch(
        "/api/me/settings/tools.mailapi",
        json={"signature": "-- A", "accounts": {"primary": {"username": "alice", "password": "hunter2"}}},
        headers=api.jwt_headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["values"]["signature"] == {"value": "-- A", "source": "user"}
    assert body["values"]["accounts"]["primary"]["password"] == {"value": {"set": True}, "source": "user"}
    assert body["missing"] == ["accounts.primary.host"]
    assert "hunter2" not in json.dumps(body)
    assert "hunter2" not in api.client.get("/api/me/settings/tools.mailapi", headers=api.jwt_headers).text

    cleared = api.client.patch(
        "/api/me/settings/tools.mailapi", json={"accounts": {"primary": None}}, headers=api.jwt_headers
    ).json()
    assert cleared["values"]["accounts"] == {}  # resetting every field removes the entry


def test_views_show_what_each_field_inherits(api: AuthedApp) -> None:
    _make_admin(api)
    api.client.patch("/api/settings/app/tools.mailapi", json={"host": "mail.example.com"}, headers=api.jwt_headers)

    # No account yet: the default entry is still shown, starting from the admin's server.
    first = api.client.get("/api/me/settings/tools.mailapi", headers=api.jwt_headers).json()
    assert first["values"]["accounts"] == {}
    assert first["inherited"]["accounts"]["primary"]["host"] == {"value": "mail.example.com", "source": "app"}
    assert first["inherited"]["accounts"]["primary"]["password"] == {"value": {"set": False}, "source": "default"}
    assert first["inherited"]["signature"] == {"value": "", "source": "default"}
    assert "host" not in first["inherited"]  # app-only, like in `values`

    # The identity's own value does not hide what a reset falls back to.
    mine = api.client.patch(
        "/api/me/settings/tools.mailapi",
        json={"accounts": {"primary": {"host": "imap.alice.test", "password": "hunter2"}}},
        headers=api.jwt_headers,
    ).json()
    assert mine["values"]["accounts"]["primary"]["host"] == {"value": "imap.alice.test", "source": "user"}
    assert mine["inherited"]["accounts"]["primary"]["host"] == {"value": "mail.example.com", "source": "app"}
    assert "hunter2" not in json.dumps(mine)

    # The app view inherits from env vars and defaults only.
    app = api.client.get("/api/settings/app/tools.mailapi", headers=api.jwt_headers).json()
    assert app["values"]["host"] == {"value": "mail.example.com", "source": "app"}
    assert app["inherited"]["host"] == {"value": "", "source": "default"}
    assert "accounts" not in app["inherited"]


def test_app_fields_inherit_their_env_var(api: AuthedApp, monkeypatch: pytest.MonkeyPatch) -> None:
    _make_admin(api)
    monkeypatch.setenv("PINCER_TOOLS__MAILAPI__HOST", "env.example.com")
    with override_registry([Mail]):
        api.client.patch("/api/settings/app/tools.mailapi", json={"host": "mail.example.com"}, headers=api.jwt_headers)
        app = api.client.get("/api/settings/app/tools.mailapi", headers=api.jwt_headers).json()
    assert app["inherited"]["host"] == {"value": "env.example.com", "source": "env"}


def test_errors(api: AuthedApp) -> None:
    unknown = api.client.get("/api/me/settings/tools.nope", headers=api.jwt_headers)
    assert unknown.status_code == 404

    refused = api.client.patch(
        "/api/me/settings/tools.mailapi", json={"host": "x", "colour": "red"}, headers=api.jwt_headers
    )
    assert refused.status_code == 422
    assert set(refused.json()["detail"]["errors"]) == {"host", "colour"}

    bad_id = api.client.patch(
        "/api/me/settings/tools.mailapi", json={"accounts": {"work": {"username": "a"}}}, headers=api.jwt_headers
    )
    assert bad_id.status_code == 422


def test_schema(api: AuthedApp) -> None:
    user = api.client.get("/api/settings/schema", headers=api.jwt_headers).json()
    mail = user["properties"]["tools"]["properties"]["mailapi"]
    assert set(mail["properties"]) == {"signature", "accounts"}

    _make_admin(api)
    app = api.client.get("/api/settings/schema?scope=app", headers=api.jwt_headers).json()
    assert set(app["properties"]["tools"]["properties"]["mailapi"]["properties"]) == {"host", "signature"}


async def test_an_inactive_admin_is_refused(migrated_db: str) -> None:
    from fastapi import HTTPException

    from pincer.api.auth import require_admin
    from pincer.services.auth import AuthIdentity
    from pincer.services.identity import IdentityService

    identities = IdentityService(migrated_db)
    await identities.create_profile("root")
    await identities.update_profile("root", {"is_admin": True})
    caller = AuthIdentity("root", "jwt")
    assert await require_admin(caller, identities) is caller

    await identities.set_active("root", False)
    with pytest.raises(HTTPException) as refused:
        await require_admin(caller, identities)
    assert refused.value.status_code == 403
