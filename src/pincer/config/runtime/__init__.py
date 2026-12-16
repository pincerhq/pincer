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
    "missing",
    "namespace_named",
    "schema",
    "update",
]


def check_registry() -> None:
    """Build the registry now, so a broken settings schema stops startup
    (`SettingsSchemaError`) instead of failing the first request."""
    get_registry()
