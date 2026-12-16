"""Runtime settings on the database: resolve them for the app or an
identity, explain where each value comes from, and save changes.

The schema, the registry and the resolution rules are `pincer.config.runtime`;
this service loads a namespace's rows (both layers in one query), hands them
to those rules, and owns the transaction a change and its audit row are
written in.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any

import sqlalchemy as sa
from fastapi import Depends

from pincer.config.runtime import APP, USER, RuntimeEntry, RuntimeSettings, Scope, SettingsError, _crypto, get_registry
from pincer.config.runtime._resolve import (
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
    from pathlib import Path

    from sqlmodel.ext.asyncio.session import AsyncSession

    from pincer.config.runtime._registry import NamespaceSpec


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

    async def explain(self, model: type[RuntimeSettings], user: str | None = None) -> dict[str, Any]:
        """Each field's value and where it came from (`default`, `env`, `app`,
        `user`). A secret's value is `{"set": bool}`."""
        return (await self._resolved(namespace_spec(model), user)).explain()

    async def view(self, model: type[RuntimeSettings], user: str | None = None) -> dict[str, Any]:
        """What the settings API shows, from one read: the values with their
        sources, and what is still missing."""
        resolved = await self._resolved(namespace_spec(model), user)
        return {"namespace": model.settings_namespace, "values": resolved.explain(), "missing": resolved.missing()}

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

            existing = layers.layer(scope)
            prefix = len(ns.namespace) + 1
            audited: dict[str, Any] = {}
            for key, (spec, value) in planned.items():
                row = existing.get(key)
                if value is None:
                    if row is not None:
                        await repo.remove([row])  # type: ignore[list-item]
                        audited[key[prefix:]] = None
                    continue
                target = repo.stage(row, profile_id=profile_id, key=key)  # type: ignore[arg-type]
                if spec.secret:
                    sealed = _crypto.seal(value.get_secret_value(), row_id=target.id, key=key)
                    repo.write(target, sealed=sealed, actor=actor)
                    audited[key[prefix:]] = "<redacted>"
                    continue
                stored = spec.to_json(value)
                if row is not None and row.secret is None and row.value == stored:
                    continue
                repo.write(target, value=stored, actor=actor)
                audited[key[prefix:]] = stored
            if audited:
                await _audit(session, ns, scope, user, actor, audited)
        return list(audited)


async def _views(repo: RuntimeSettingRepository, ns: NamespaceSpec, profile_id: str | None) -> list[Layers]:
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
    kept = {registry.group_of(row.key) for row in rows if row.profile_id == to_profile_id}
    moving: dict[str, list[RuntimeSetting]] = {}
    for row in rows:
        if row.profile_id == from_profile_id:
            moving.setdefault(registry.group_of(row.key), []).append(row)

    # The entries the target sees today, per collection: its own and the app's.
    seen: dict[str, set[str]] = {}
    for row in [*rows, *await repo.app_rows()]:
        if row.profile_id != from_profile_id and (entry := registry.entry_of(row.key)) is not None:
            coll, entry_id = entry
            if (USER if row.profile_id else APP) in coll.fields[row.key.rsplit(".", 1)[1]].scopes:
                seen.setdefault(coll.prefix, set()).add(entry_id)

    def order(group: str) -> tuple[int, str]:
        entry = registry.entry_of(moving[group][0].key)
        return (0 if entry is not None and entry[1] == entry[0].collection.default else 1, group)

    drop: list[RuntimeSetting] = []
    move: list[str] = []
    for group in sorted(moving, key=order):
        group_rows = moving[group]
        entry = registry.entry_of(group_rows[0].key)
        if (
            group in kept
            or entry is not None
            and len(seen.setdefault(entry[0].prefix, set()) | {entry[1]}) > (entry[0].collection.max_entries)
        ):
            drop += group_rows
        else:
            if entry is not None:
                seen[entry[0].prefix].add(entry[1])
            move += [row.id for row in group_rows]
    await repo.remove(drop)
    await repo.move(move, to_profile_id)


@dataclass(frozen=True)
class StoredSettings:
    """What `pincer doctor` checks of the stored rows. `table` is False when
    the database has no `pincer_settings` table yet (not migrated)."""

    table: bool

    #: Keys no registered field claims and `RENAMED` does not cover.
    orphans: list[str]
    #: Old keys of `RENAMED` still stored: their data migration has not run.
    pending_renames: list[str]
    secrets: int


def stored_settings(db_path: Path) -> StoredSettings | None:
    """For `pincer doctor`; None when there is no database yet."""
    from pincer.services.base import query_sync

    registry = get_registry()

    async def read(session: AsyncSession) -> StoredSettings:
        def has_table(sync: Any) -> bool:
            return bool(sa.inspect(sync.connection()).has_table(RuntimeSetting.__tablename__))

        if not await session.run_sync(has_table):
            return StoredSettings(False, [], [], 0)
        repo = RuntimeSettingRepository(session)
        keys = sorted(key for key in await repo.keys() if registry.lookup(key) is None)
        renamed = [key for key in keys if key in registry.renamed]
        orphans = [key for key in keys if key not in registry.renamed]
        return StoredSettings(True, orphans, renamed, await repo.count_secrets())

    return query_sync(db_path, read)


async def get_settings_service() -> SettingsService:
    """FastAPI dependency: runtime settings on the configured database."""
    from pincer.config import get_settings_relaxed

    return SettingsService(get_database_url(get_settings_relaxed().db_path))


SettingsServiceDep = Annotated[SettingsService, Depends(get_settings_service)]
