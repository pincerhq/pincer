"""Runtime settings API: the app-level settings (admins) and the caller's own.

- `GET/PATCH /api/settings/app/{namespace}`: admin identities only.
- `GET/PATCH /api/me/settings/{namespace}`: the signed-in identity's own.
- `GET /api/settings/schema?scope=app|user`: the forms, as JSON Schema.

`GET` returns each field's value and where it came from (`default`, `env`,
`app`, `user`), and what is still missing. A secret only says whether it is
set. `PATCH` takes the changed fields, nested like the values
(`{"accounts": {"primary": {"username": "x"}}}`); `null` resets a field. An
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

router = APIRouter(tags=["settings"])

#: A PATCH body: the changed fields, nested like the values.
Changes = Annotated[dict[str, Any], Body()]


def _model(namespace: str) -> type[RuntimeSettings]:
    try:
        return runtime.namespace_named(namespace)
    except UnknownNamespaceError as e:
        raise HTTPException(status_code=404, detail=f"Unknown settings namespace '{namespace}'") from e


def _refused(error: SettingsError) -> HTTPException:
    return HTTPException(status_code=422, detail={"message": str(error), "errors": error.errors})


async def _view(model: type[RuntimeSettings], user: str | None) -> dict[str, Any]:
    if user is None:
        needed = (await runtime.get(model)).missing()
    else:
        needed = await runtime.missing(model, user)
    return {
        "namespace": model.settings_namespace,
        "values": await runtime.explain(model, user),
        "missing": needed,
    }


async def _patch(
    model: type[RuntimeSettings], scope: runtime.Scope, body: dict[str, Any], user: str | None, actor: str
) -> dict[str, Any]:
    try:
        await runtime.update(model, scope, runtime.flatten(model, body), user=user, actor=actor)
    except SettingsError as e:
        raise _refused(e) from e
    return await _view(model, user)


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
async def get_app_settings(namespace: str, identity: AdminIdentity) -> dict[str, Any]:
    """The app-level values of a namespace, with their sources."""
    return await _view(_model(namespace), None)


@router.patch("/api/settings/app/{namespace}")
async def patch_app_settings(namespace: str, identity: AdminIdentity, body: Changes) -> dict[str, Any]:
    """Change app-level values; `null` resets one to its env var or default."""
    return await _patch(_model(namespace), APP, body, None, identity.pincer_user_id)


@router.get("/api/me/settings/{namespace}")
async def get_my_settings(namespace: str, identity: CurrentIdentity) -> dict[str, Any]:
    """The caller's resolved values of a namespace, with their sources."""
    return await _view(_model(namespace), identity.pincer_user_id)


@router.patch("/api/me/settings/{namespace}")
async def patch_my_settings(namespace: str, identity: CurrentIdentity, body: Changes) -> dict[str, Any]:
    """Change the caller's own values; `null` resets one to the app value."""
    return await _patch(_model(namespace), USER, body, identity.pincer_user_id, identity.pincer_user_id)
