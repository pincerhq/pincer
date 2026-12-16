"""Runtime settings: levels 2 and 3 of Pincer's settings.

1. **Env vars** (`pincer.config.Settings`): fixed while Pincer runs.
2. **App settings**: changed through the API; an env var can set the default.
3. **User settings**: each identity's own values.

A namespace (`tools.email`) is a `RuntimeSettings` model in code: its fields,
defaults, validation and which scopes (`APP`, `USER`) may set each field. The
`pincer_settings` table holds only overrides, one row per field, and each
field resolves from the most specific layer that has a value:

    user row → app row → env var (app-scope fields only) → default in code

Callers use `get`. `explain`, `update` and `schema` serve the settings API.
The registry, resolution, encryption and row access are internal
(`_registry`, `_resolve`, `_crypto`, `_store`). See
docs/core-components/settings.md.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pincer.config.runtime._model import (
    APP,
    USER,
    AppOnly,
    Collection,
    RuntimeEntry,
    RuntimeSettings,
    Scope,
    SettingsError,
    SettingsSchemaError,
    UnknownNamespaceError,
    UserOnly,
)
from pincer.config.runtime._registry import get_registry
from pincer.config.runtime._resolve import (
    explain,
    flatten,
    get,
    get_entry,
    missing,
    namespace_named,
    schema,
    update,
)

if TYPE_CHECKING:
    from pathlib import Path

    from sqlmodel.ext.asyncio.session import AsyncSession

__all__ = [
    "APP",
    "USER",
    "AppOnly",
    "Collection",
    "RuntimeEntry",
    "RuntimeSettings",
    "Scope",
    "SettingsError",
    "SettingsSchemaError",
    "UnknownNamespaceError",
    "UserOnly",
    "check_registry",
    "explain",
    "flatten",
    "get",
    "get_entry",
    "merge_identities",
    "missing",
    "namespace_named",
    "schema",
    "stored_settings",
    "update",
]


def check_registry() -> None:
    """Build the registry now, so a broken settings schema stops startup
    (`SettingsSchemaError`) instead of failing the first request."""
    get_registry()


async def merge_identities(session: AsyncSession, from_profile_id: str, to_profile_id: str) -> None:
    """On an identity merge, inside its transaction: move the merged
    identity's settings to the one it folds into, per namespace or collection
    entry. Where the target already has settings, it keeps its own."""
    from pincer.config.runtime._store import merge

    await merge(session, from_profile_id, to_profile_id, get_registry())


def stored_settings(db_path: Path) -> tuple[list[str], int] | None:
    """For `pincer doctor`: (stored keys no registered field claims, number of
    secret rows). None when there is no database yet."""
    from sqlalchemy import func
    from sqlmodel import col, select

    from pincer.config.runtime._store import orphan_keys
    from pincer.models.settings import RuntimeSetting
    from pincer.services.base import query_sync

    registry = get_registry()

    async def read(session: AsyncSession) -> tuple[list[str], int]:
        sealed = select(func.count()).select_from(RuntimeSetting).where(col(RuntimeSetting.secret).is_not(None))
        return await orphan_keys(session, registry), int((await session.exec(sealed)).one())

    return query_sync(db_path, read)
