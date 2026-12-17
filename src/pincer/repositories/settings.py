"""Runtime settings rows: `pincer_settings`. Used by the services layer
(`pincer.services.settings`, and `pincer.services.identity` when it prunes)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy import delete, func, or_, update
from sqlmodel import col, select

from pincer.db.dialect import dialect_of
from pincer.db.ids import new_id
from pincer.models.identity import IdentityProfile, profile_id_of
from pincer.models.settings import RuntimeSetting
from pincer.repositories.base import BaseRepository

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy import ColumnElement

    from pincer.config.runtime.crypto import Sealed


def _in_namespace(namespace: str) -> ColumnElement[bool]:
    return col(RuntimeSetting.key).startswith(namespace + ".", autoescape=True)


class RuntimeSettingRepository(BaseRepository[RuntimeSetting, str]):
    model = RuntimeSetting

    async def profile_id(self, name: str) -> str | None:
        """The profile `id` of an identity name; None for a name with no profile."""
        query = select(col(IdentityProfile.id)).where(col(IdentityProfile.pincer_user_id) == name)
        found = (await self.session.exec(query)).one_or_none()
        return None if found is None else str(found)

    async def rows(
        self, namespace: str, *, user: str | None = None, profile_id: str | None = None
    ) -> list[RuntimeSetting]:
        """A namespace's app rows, plus one identity's rows (by name or by
        profile id) when given: both layers in one query."""
        owner: ColumnElement[bool] = col(RuntimeSetting.profile_id).is_(None)
        if profile_id is not None:
            owner = or_(owner, col(RuntimeSetting.profile_id) == profile_id)
        elif user is not None:
            owner = or_(owner, col(RuntimeSetting.profile_id) == profile_id_of(user))
        return list((await self.session.exec(select(RuntimeSetting).where(_in_namespace(namespace), owner))).all())

    async def lock(self, namespace: str) -> None:
        """Hold the namespace's write lock until the transaction ends, before
        anything is read: concurrent changes to one namespace run one after
        the other, so a first row is never inserted twice and an entry limit
        is never checked against rows another change is writing. Postgres: a
        transaction advisory lock per namespace. SQLite: a no-op write, which
        takes the database write lock (SQLite has no finer lock)."""
        if dialect_of(self.session) == "postgresql":
            await self.session.exec(select(func.pg_advisory_xact_lock(func.hashtext(f"pincer_settings:{namespace}"))))
        else:
            await self.session.exec(update(RuntimeSetting).where(sa.false()).values(key=RuntimeSetting.key))

    async def in_namespace(self, namespace: str) -> list[RuntimeSetting]:
        """Every row of a namespace: the app's and every identity's."""
        return list((await self.session.exec(select(RuntimeSetting).where(_in_namespace(namespace)))).all())

    async def app_rows(self) -> list[RuntimeSetting]:
        query = select(RuntimeSetting).where(col(RuntimeSetting.profile_id).is_(None))
        return list((await self.session.exec(query)).all())

    async def delete_orphaned(self) -> int:
        """Drop identity rows whose profile is gone (SQLite has no cascade)."""
        stmt = delete(RuntimeSetting).where(
            col(RuntimeSetting.profile_id).is_not(None),
            col(RuntimeSetting.profile_id).notin_(select(col(IdentityProfile.id))),
        )
        return int((await self.session.exec(stmt)).rowcount)

    def stage(self, existing: RuntimeSetting | None, *, profile_id: str | None, key: str) -> RuntimeSetting:
        """The row to write a key's value into: the existing one, or a new one
        with its `id` minted now (a secret is sealed for that id)."""
        return existing or RuntimeSetting(id=new_id(), profile_id=profile_id, key=key, updated_at=datetime.now(UTC))

    def write(self, row: RuntimeSetting, *, value: Any = None, sealed: Sealed | None = None, actor: str | None) -> None:
        """Stage a row's new value: a plain JSON value, or a sealed secret."""
        row.value = None if sealed is not None else value
        row.secret = sealed.value if sealed is not None else None
        row.key_version = sealed.key_version if sealed is not None else None
        row.updated_at = datetime.now(UTC)
        row.updated_by = actor
        self.session.add(row)

    async def remove(self, rows: Sequence[RuntimeSetting]) -> None:
        for row in rows:
            await self.session.delete(row)

    async def owned(self, profile_ids: Sequence[str]) -> list[RuntimeSetting]:
        query = select(RuntimeSetting).where(col(RuntimeSetting.profile_id).in_(list(profile_ids)))
        return list((await self.session.exec(query)).all())

    async def move(self, row_ids: Sequence[str], profile_id: str) -> None:
        """Give rows to another profile. The seal is bound to the row id, so a
        secret moves as it is."""
        if row_ids:
            stmt = update(RuntimeSetting).where(col(RuntimeSetting.id).in_(list(row_ids))).values(profile_id=profile_id)
            await self.session.exec(stmt)

    async def keys(self) -> list[str]:
        return [str(key) for key in (await self.session.exec(select(col(RuntimeSetting.key)).distinct())).all()]

    async def secrets(self) -> list[RuntimeSetting]:
        """Every row holding a sealed secret."""
        return list(
            (await self.session.exec(select(RuntimeSetting).where(col(RuntimeSetting.secret).is_not(None)))).all()
        )
