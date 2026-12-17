"""Runtime settings API: the app-level settings (admins) and the caller's own.

- `GET/PATCH /api/settings/app/{namespace}`: admin identities, signed in (not an API key).
- `GET/PATCH /api/me/settings/{namespace}`: the signed-in identity's own.
- `GET /api/settings/schema?scope=app|user`: the forms, as JSON Schema.

`GET` returns the value of each field the view's scope may set and where it
came from (`default`, `env`, `app`, `user`), and what is still missing. A
secret only says whether it is set. `PATCH` takes the changed fields, nested
like the values (`{"accounts": {"primary": {"username": "x"}}}`); `null`
resets a field, and an empty secret leaves the stored one as it is. An
unknown namespace is 404; an unknown field, a field outside the caller's
scope or an invalid value is 422, and nothing is saved.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, HTTPException, Query

from pincer.api.auth import AdminIdentity, CurrentIdentity, require_admin
from pincer.config import runtime
from pincer.config.runtime import APP, USER, RuntimeSettings, SettingsError, UnknownNamespaceError
from pincer.services.identity import IdentityServiceDep
from pincer.services.settings import SettingsService, SettingsServiceDep

router = APIRouter(tags=["settings"])

#: A PATCH body: the changed fields, nested like the values.
Changes = Annotated[dict[str, Any], Body()]


def _model(namespace: str) -> type[RuntimeSettings]:
    try:
        return runtime.namespace_named(namespace)
    except UnknownNamespaceError as e:
        raise HTTPException(status_code=404, detail=f"Unknown settings namespace '{namespace}'") from e


async def _patch(
    settings: SettingsService,
    model: type[RuntimeSettings],
    scope: runtime.Scope,
    body: dict[str, Any],
    user: str | None,
    actor: str,
) -> dict[str, Any]:
    try:
        await settings.update(model, scope, runtime.flatten(model, body, scope), user=user, actor=actor)
    except SettingsError as e:
        raise HTTPException(status_code=422, detail={"message": str(e), "errors": e.errors}) from e
    return await settings.view(model, user)


@router.get("/api/settings/schema")
async def settings_schema(
    identity: CurrentIdentity, identities: IdentityServiceDep, scope: Literal["app", "user"] = Query(default=USER)
) -> dict[str, Any]:
    """The JSON Schema of every namespace, with only the fields `scope` may
    set. The app scope's (which names the env vars) is for admins."""
    if scope == APP:
        await require_admin(identity, identities)
    return runtime.schema(scope)


@router.get("/api/settings/app/{namespace}")
async def get_app_settings(namespace: str, identity: AdminIdentity, settings: SettingsServiceDep) -> dict[str, Any]:
    """The app-level values of a namespace, with their sources."""
    return await settings.view(_model(namespace))


@router.patch("/api/settings/app/{namespace}")
async def patch_app_settings(
    namespace: str, identity: AdminIdentity, settings: SettingsServiceDep, body: Changes
) -> dict[str, Any]:
    """Change app-level values; `null` resets one to its env var or default."""
    return await _patch(settings, _model(namespace), APP, body, None, identity.pincer_user_id)


@router.get("/api/me/settings/{namespace}")
async def get_my_settings(namespace: str, identity: CurrentIdentity, settings: SettingsServiceDep) -> dict[str, Any]:
    """The caller's resolved values of a namespace, with their sources."""
    return await settings.view(_model(namespace), identity.pincer_user_id)


@router.patch("/api/me/settings/{namespace}")
async def patch_my_settings(
    namespace: str, identity: CurrentIdentity, settings: SettingsServiceDep, body: Changes
) -> dict[str, Any]:
    """Change the caller's own values; `null` resets one to the app value."""
    user = identity.pincer_user_id
    return await _patch(settings, _model(namespace), USER, body, user, user)
