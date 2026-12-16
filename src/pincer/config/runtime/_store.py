"""Reads and writes `pincer_settings` rows. Internal: only this package
touches the table, so its access lives here rather than in `repositories/`."""

from __future__ import annotations

from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import ColumnElement, delete, or_, update
from sqlmodel import col, select

from pincer.config.runtime import _crypto
from pincer.models.identity import IdentityProfile, profile_id_of
from pincer.models.settings import RuntimeSetting

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable

    from sqlmodel.ext.asyncio.session import AsyncSession

    from pincer.config.runtime._registry import Registry

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def unit_of_work(url: str | None, session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    """The caller's session, or a new `session_scope` on `url` (default: the configured database)."""
    if session is not None:
        yield session
        return
    from pincer.db.session import session_scope

    async with session_scope(url) as own:
        yield own


async def profile_id(session: AsyncSession, name: str) -> str | None:
    """The profile `id` of an identity name, None for a name with no profile."""
    row = await session.exec(select(col(IdentityProfile.id)).where(col(IdentityProfile.pincer_user_id) == name))
    found = row.one_or_none()
    return None if found is None else str(found)


async def rows(session: AsyncSession, namespace: str, user: str | None) -> list[RuntimeSetting]:
    """The namespace's app rows, plus `user`'s rows when a name is given:
    both layers in one query."""
    scope: ColumnElement[bool] = col(RuntimeSetting.profile_id).is_(None)
    if user is not None:
        scope = or_(scope, col(RuntimeSetting.profile_id) == profile_id_of(user))
    query = select(RuntimeSetting).where(col(RuntimeSetting.key).startswith(namespace + ".", autoescape=True), scope)
    return list((await session.exec(query)).all())  # type: ignore[call-overload]


async def scope_rows(session: AsyncSession, namespace: str, pid: str | None) -> dict[str, RuntimeSetting]:
    """One scope's rows of a namespace by key: the app's (`pid` None) or one profile's."""
    owner = col(RuntimeSetting.profile_id).is_(None) if pid is None else col(RuntimeSetting.profile_id) == pid
    query = select(RuntimeSetting).where(col(RuntimeSetting.key).startswith(namespace + ".", autoescape=True), owner)
    return {row.key: row for row in (await session.exec(query)).all()}  # type: ignore[call-overload]


def put(
    session: AsyncSession,
    existing: RuntimeSetting | None,
    *,
    pid: str | None,
    key: str,
    value: Any,
    secret: tuple[str, int] | None,
    actor: str | None,
) -> None:
    """Insert or update one row; `secret` is (sealed value, key version) for a secret field."""
    row = existing or RuntimeSetting(profile_id=pid, key=key)
    row.value = None if secret is not None else value
    row.secret, row.key_version = secret if secret is not None else (None, None)
    row.updated_at = datetime.now(UTC).isoformat()
    row.updated_by = actor
    session.add(row)


async def remove(session: AsyncSession, row: RuntimeSetting) -> None:
    await session.delete(row)


async def all_keys(session: AsyncSession) -> list[str]:
    query = select(col(RuntimeSetting.key)).distinct()
    return [str(key) for key in (await session.exec(query)).all()]  # type: ignore[call-overload]


async def orphan_keys(session: AsyncSession, registry: Registry) -> list[str]:
    """Stored keys no registered field claims: a removed field, a renamed
    one without its `RENAMED` entry, or an entry id no longer allowed."""
    return sorted(key for key in await all_keys(session) if registry.lookup(key) is None)


def group_of(registry: Registry, key: str) -> str:
    """What a key moves with on a merge: its collection entry
    (`tools.email.accounts.primary`), else its namespace, else itself."""
    for ns in registry.by_namespace.values():
        if key.startswith(ns.namespace + "."):
            rest = key[len(ns.namespace) + 1 :].split(".")
            if len(rest) == 3 and rest[0] in ns.collections:
                return f"{ns.namespace}.{rest[0]}.{rest[1]}"
            return ns.namespace
    return key


def _by_group(registry: Registry, settings: Iterable[RuntimeSetting]) -> dict[str, list[RuntimeSetting]]:
    groups: dict[str, list[RuntimeSetting]] = defaultdict(list)
    for row in settings:
        groups[group_of(registry, row.key)].append(row)
    return groups


async def merge(session: AsyncSession, from_pid: str, to_pid: str, registry: Registry) -> None:
    """Move one identity's settings to another, per namespace or collection
    entry, never per field: where the target has any row in a group, it keeps
    its own and the moving identity's rows there are deleted; elsewhere they
    move. Mixing fields would make, say, a mailbox of one identity's username
    and the other's password.

    A secret is sealed to its profile, so a moving secret is opened and sealed
    again for the target; one that cannot be opened (no key) is dropped.
    """
    owned = select(RuntimeSetting).where(col(RuntimeSetting.profile_id).in_([from_pid, to_pid]))
    every = list((await session.exec(owned)).all())  # type: ignore[call-overload]
    kept = _by_group(registry, (row for row in every if row.profile_id == to_pid))
    moving = _by_group(registry, (row for row in every if row.profile_id == from_pid))
    for group, group_rows in moving.items():
        if group in kept:
            ids = [row.id for row in group_rows]
            await session.exec(delete(RuntimeSetting).where(col(RuntimeSetting.id).in_(ids)))  # type: ignore[call-overload]
            continue
        for row in group_rows:
            if row.secret is not None:
                plain = _crypto.open_sealed(row.secret, row.key_version, key=row.key, profile_id=from_pid)
                if plain is None:
                    logger.warning("settings_secret_dropped_on_merge", key=row.key)
                    await session.exec(delete(RuntimeSetting).where(col(RuntimeSetting.id) == row.id))  # type: ignore[call-overload]
                    continue
                sealed, version = _crypto.seal(plain, key=row.key, profile_id=to_pid)
                await session.exec(
                    update(RuntimeSetting)  # type: ignore[call-overload]
                    .where(col(RuntimeSetting.id) == row.id)
                    .values(profile_id=to_pid, secret=sealed, key_version=version)
                )
            else:
                await session.exec(
                    update(RuntimeSetting).where(col(RuntimeSetting.id) == row.id).values(profile_id=to_pid)  # type: ignore[call-overload]
                )
