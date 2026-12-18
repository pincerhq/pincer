"""Runtime settings on the database: resolve them for the app or an
identity, explain where each value comes from, and save changes.

The schema, the registry and the resolution rules are `pincer.config.runtime`;
this service loads a namespace's rows (both layers in one query), hands them
to those rules, and owns the transaction a change and its audit row are
written in.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any

import sqlalchemy as sa
from fastapi import Depends

from pincer.config.runtime import APP, USER, RuntimeEntry, RuntimeSettings, Scope, SettingsError, crypto, get_registry
from pincer.config.runtime.resolve import (
    Layers,
    Resolved,
    check_entry_limits,
    collection_for,
    namespace_spec,
    plan_changes,
)
from pincer.db.engine import get_database_url
from pincer.db.session import session_scope
from pincer.models.settings import RuntimeSetting
from pincer.repositories.audit import AuditLogRepository
from pincer.repositories.settings import RuntimeSettingRepository
from pincer.security.audit import AuditAction, AuditEntry
from pincer.services.audit import to_row
from pincer.services.base import DatabaseService

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from sqlmodel.ext.asyncio.session import AsyncSession

    from pincer.config.runtime.registry import CollectionSpec, FieldSpec, NamespaceSpec, Registry
    from pincer.config.runtime.resolve import StoredRow


class SettingsService(DatabaseService):
    """Runtime settings of one database. `user` is an identity name, or None
    for the app-level values; a name with no profile has no user rows."""

    async def _resolved(self, ns: NamespaceSpec, user: str | None) -> Resolved:
        async with session_scope(self._url) as session:
            rows = await RuntimeSettingRepository(session).rows(ns.namespace, user=user)
        return Resolved(ns, Layers.of(rows))

    async def get[M: RuntimeSettings](self, model: type[M], user: str | None = None) -> M:
        """The namespace's settings, resolved for `user`."""
        return (await self._resolved(namespace_spec(model), user)).model()  # type: ignore[return-value]

    async def resolve[M: RuntimeSettings](self, model: type[M], user: str | None = None) -> tuple[M, list[str]]:
        """The settings and what is still missing, from one read."""
        resolved = await self._resolved(namespace_spec(model), user)
        return resolved.model(), resolved.missing()  # type: ignore[return-value]

    async def get_entry[E: RuntimeEntry](
        self, entry: type[E], user: str | None = None, entry_id: str | None = None
    ) -> E:
        """One collection entry for `user`, with its fallbacks filled in, even
        when it has no row yet (its `missing()` then says what to set).
        `entry_id` defaults to the collection's `default`."""
        ns, coll = collection_for(entry)
        chosen = entry_id or coll.collection.default
        if chosen not in coll.collection.ids:
            raise SettingsError(f"{coll.prefix}{chosen}: not an allowed entry id")
        return (await self._resolved(ns, user)).entry(coll, chosen)  # type: ignore[return-value]

    async def write_stamp(self, model: type[RuntimeSettings], name: str, user: str | None = None) -> str | None:
        """A marker of the stored write that sets the namespace field `name`
        for `user` (their row, else the app's). It changes with every write,
        so a caller can tell one change from the next; None while no row sets
        the field (its value comes from the env or the default)."""
        ns = namespace_spec(model)
        if name not in ns.fields:
            raise SettingsError(f"{ns.namespace}.{name}: not a field of the namespace")
        key = ns.fields[name].key
        async with session_scope(self._url) as session:
            rows = await RuntimeSettingRepository(session).rows(ns.namespace, user=user)
        layers = Layers.of(rows)
        row = layers.user.get(key) or layers.app.get(key)
        return None if row is None else f"{row.id}@{row.updated_at.isoformat()}"

    async def explain(self, model: type[RuntimeSettings], user: str | None = None) -> dict[str, Any]:
        """Each field's value and where it came from (`default`, `env`, `app`,
        `user`). A secret's value is `{"set": bool}`."""
        return (await self._resolved(namespace_spec(model), user)).explain()

    async def view(self, model: type[RuntimeSettings], user: str | None = None) -> dict[str, Any]:
        """What the settings API shows, from one read: the values of the
        fields the view's scope may set (the user scope for `user`, else the
        app scope) with their sources, what each would be without the view's
        own rows (`inherited`), and everything still missing."""
        resolved = await self._resolved(namespace_spec(model), user)
        scope = USER if user is not None else APP
        return {
            "namespace": model.settings_namespace,
            "values": resolved.explain(scope),
            "inherited": resolved.inherited(scope),
            "missing": resolved.missing(),
        }

    async def update(
        self,
        model: type[RuntimeSettings],
        scope: Scope,
        changes: dict[str, Any],
        *,
        user: str | None = None,
        actor: str | None = None,
    ) -> list[str]:
        """Save changes to one scope of a namespace: the app's, or `user`'s.

        `changes` maps a field (`smtp_host`) or an entry field
        (`accounts.primary.username`) to its new value; `None` resets it,
        deleting its row. Every key is checked against its scopes and every
        value validated before anything is written; a refusal raises
        `SettingsError` and writes nothing. Completeness is not checked: a
        partial setup saves.

        Only changed rows are written, in one transaction with a
        `CONFIG_CHANGE` audit row in which secret values are redacted.
        Returns the changed keys, relative to the namespace.
        """
        ns = namespace_spec(model)
        if scope not in (APP, USER):
            raise SettingsError(f"unknown scope {scope!r}")
        if (scope == USER) != (user is not None):
            raise SettingsError("user settings need a user, app settings must not have one")
        planned = plan_changes(ns, scope, changes)

        async with session_scope(self._url) as session:
            repo = RuntimeSettingRepository(session)
            profile_id = None
            if user is not None:
                profile_id = await repo.profile_id(user)
                if profile_id is None:
                    raise SettingsError(f"unknown identity {user!r}")
            await repo.lock(ns.namespace)
            for view in await _views(repo, ns, profile_id):
                check_entry_limits(ns, view, scope, planned)
            layers = Layers.of(await repo.rows(ns.namespace, profile_id=profile_id))

            audited = await _apply(
                repo, planned, layers.layer(scope), profile_id=profile_id, actor=actor, prefix=len(ns.namespace) + 1
            )
            if audited:
                await _audit(session, ns, scope, user, actor, audited)
        return list(audited)


async def _apply(
    repo: RuntimeSettingRepository,
    planned: dict[str, tuple[FieldSpec, Any]],
    existing: dict[str, RuntimeSetting],
    *,
    profile_id: str | None,
    actor: str | None,
    prefix: int,
) -> dict[str, Any]:
    """Write the planned changes over the scope's `existing` rows: delete a
    reset, seal a secret, skip a value already stored. Returns what the audit
    records, by key relative to the namespace (`prefix` cut), secrets
    redacted."""
    audited: dict[str, Any] = {}
    for key, (spec, value) in planned.items():
        row = existing.get(key)
        if value is None:
            if row is not None:
                await repo.remove([row])
                audited[key[prefix:]] = None
            continue
        if not spec.secret and row is not None and row.secret is None and row.value == spec.to_json(value):
            continue
        target = repo.stage(row, profile_id=profile_id, key=key)
        if spec.secret:
            repo.write(target, sealed=crypto.seal(value.get_secret_value(), row_id=target.id, key=key), actor=actor)
            audited[key[prefix:]] = "<redacted>"
        else:
            repo.write(target, value=(stored := spec.to_json(value)), actor=actor)
            audited[key[prefix:]] = stored
    return audited


async def _views(
    repo: RuntimeSettingRepository, ns: NamespaceSpec, profile_id: str | None
) -> list[Layers[RuntimeSetting]]:
    """The views a change to one scope can alter: one identity's for a user
    change; for an app change, the app's own and every identity's over it."""
    if profile_id is not None:
        return [Layers.of(await repo.rows(ns.namespace, profile_id=profile_id))]
    rows = await repo.in_namespace(ns.namespace)
    app = [row for row in rows if row.profile_id is None]
    owners = {row.profile_id for row in rows if row.profile_id is not None}
    return [Layers.of(app)] + [Layers.of([*app, *(r for r in rows if r.profile_id == pid)]) for pid in sorted(owners)]


async def _audit(
    session: AsyncSession, ns: NamespaceSpec, scope: Scope, user: str | None, actor: str | None, changes: dict[str, Any]
) -> None:
    entry = AuditEntry(
        user_id=actor or "system",
        action=AuditAction.CONFIG_CHANGE,
        tool="settings",
        input_summary=f"{scope} {ns.namespace}: {', '.join(sorted(changes))}",
        approved=True,
        metadata={"scope": scope, "namespace": ns.namespace, "profile": user, "changes": changes},
    )
    await AuditLogRepository(session).add_many([to_row(entry)])


async def merge_identity_settings(session: AsyncSession, from_profile_id: str, to_profile_id: str) -> None:
    """On an identity merge, inside its transaction: move one identity's
    settings to another per namespace or collection entry, never per field.

    Where the target has any row in a group it keeps its own and the moving
    identity's rows there are deleted; elsewhere they move. Mixing fields
    would make, say, a mailbox of one identity's username and the other's
    password. A moving entry joins the target's collection only while the
    entries the target sees stay within `max_entries` (the collection's
    default entry first, then by id); the rest are deleted."""
    registry = get_registry()
    repo = RuntimeSettingRepository(session)
    # Every namespace's lock before anything is read, in one order: a change
    # that commits meanwhile is then either seen in full or waits for the merge.
    for namespace in sorted(registry.by_namespace):
        await repo.lock(namespace)
    rows = await repo.owned([from_profile_id, to_profile_id])
    drop, move = plan_merge(registry, rows, await repo.app_rows(), from_profile_id, to_profile_id)
    await repo.remove(drop)
    await repo.move([row.id for row in move], to_profile_id)


def plan_merge[R: StoredRow](
    registry: Registry, rows: Sequence[R], app_rows: Sequence[R], from_profile_id: str, to_profile_id: str
) -> tuple[list[R], list[R]]:
    """(the rows to delete, the rows to move) of an identity merge, from both
    identities' rows and the app's. See `merge_identity_settings`."""
    kept = {registry.group_of(row.key) for row in rows if row.profile_id == to_profile_id}
    moving: dict[str, list[R]] = {}
    for row in rows:
        if row.profile_id == from_profile_id:
            moving.setdefault(registry.group_of(row.key), []).append(row)
    seen = _entries_seen(registry, [*rows, *app_rows], exclude=from_profile_id)

    def entry_of(group: str) -> tuple[CollectionSpec, str] | None:
        return registry.entry_of(moving[group][0].key)

    def order(group: str) -> tuple[int, str]:
        entry = entry_of(group)
        return (0 if entry is not None and entry[1] == entry[0].collection.default else 1, group)

    def fits(entry: tuple[CollectionSpec, str]) -> bool:
        coll, entry_id = entry
        return len(seen.get(coll.prefix, set()) | {entry_id}) <= coll.collection.max_entries

    drop: list[R] = []
    move: list[R] = []
    for group in sorted(moving, key=order):
        entry = entry_of(group)
        if group in kept or (entry is not None and not fits(entry)):
            drop += moving[group]
            continue
        if entry is not None:
            seen.setdefault(entry[0].prefix, set()).add(entry[1])
        move += moving[group]
    return drop, move


def _entries_seen(registry: Registry, rows: Iterable[StoredRow], *, exclude: str) -> dict[str, set[str]]:
    """The entries the merge target sees today, per collection prefix: from
    the rows not owned by `exclude`, in a scope the field allows."""
    seen: dict[str, set[str]] = {}
    for row in rows:
        if row.profile_id == exclude or (entry := registry.entry_of(row.key)) is None:
            continue
        coll, entry_id = entry
        if (USER if row.profile_id else APP) in coll.fields[row.key.rsplit(".", 1)[1]].scopes:
            seen.setdefault(coll.prefix, set()).add(entry_id)
    return seen


@dataclass(frozen=True)
class StoredSettings:
    """What `pincer doctor` checks of the stored rows. `table` is False when
    the database has no `pincer_settings` table yet (not migrated)."""

    table: bool

    #: Keys no registered field claims and `RENAMED` does not cover.
    orphans: list[str] = field(default_factory=list)
    #: Old keys of `RENAMED` still stored: their data migration has not run.
    pending_renames: list[str] = field(default_factory=list)
    secrets: int = 0
    #: Sealed secrets the given key does not open (all of them without a key).
    unreadable: int = 0


def stored_settings(db_path: Path, encryption_key: str) -> StoredSettings | None:
    """For `pincer doctor`; None when there is no database yet. Every stored
    secret is opened with `encryption_key` (a `PINCER_SETTINGS_ENCRYPTION_KEY`
    value) to count the ones it does not open: a changed key fails them all,
    and tools then report them as not configured."""
    from pincer.services.base import query_sync

    registry = get_registry()
    secret_key = crypto.decode_key(encryption_key)

    async def read(session: AsyncSession) -> StoredSettings:
        def has_table(sync: Any) -> bool:
            return bool(sa.inspect(sync.connection()).has_table(RuntimeSetting.__tablename__))

        if not await session.run_sync(has_table):
            return StoredSettings(table=False)
        repo = RuntimeSettingRepository(session)
        keys = sorted(key for key in await repo.keys() if registry.lookup(key) is None)
        secrets = await repo.secrets()
        unreadable = sum(
            secret_key is None
            or crypto.open_sealed(crypto.Sealed(row.secret or "", row.key_version or 0), row_id=row.id, key=secret_key)
            is None
            for row in secrets
        )
        return StoredSettings(
            table=True,
            orphans=[key for key in keys if key not in registry.renamed],
            pending_renames=[key for key in keys if key in registry.renamed],
            secrets=len(secrets),
            unreadable=unreadable,
        )

    return query_sync(db_path, read)


async def get_settings_service() -> SettingsService:
    """FastAPI dependency: runtime settings on the configured database."""
    from pincer.config import get_settings_relaxed

    return SettingsService(get_database_url(get_settings_relaxed().db_path))


SettingsServiceDep = Annotated[SettingsService, Depends(get_settings_service)]
