"""Runtime settings: the app-level and per-identity overrides of the settings
described in code (`pincer.config.runtime`).

Only overrides are stored, one row per field: a missing row means the value
comes from the next layer down (app row, env var, default in code), and
"reset to default" is deleting the row. `key` is the field's full dotted path,
e.g. `tools.email.smtp_host`, or `tools.email.accounts.primary.username` for a
field of a collection entry. Only `pincer.config.runtime` reads and writes this
table.
"""

from typing import Any

import sqlalchemy as sa
from sqlalchemy import Column, ForeignKey, Index, Integer, Text
from sqlmodel import Field, SQLModel

from pincer.db.ids import new_id
from pincer.db.types import IsoText, JsonbDocument, Uuid7

#: The WHERE clauses of the two partial unique indexes: one app row per key,
#: one row per key for each identity. A plain UNIQUE (profile_id, key) would
#: let the app scope hold the same key twice (NULLs are distinct), and
#: `NULLS NOT DISTINCT` is Postgres 15+ only, with no SQLite equivalent.
APP_SCOPE = "profile_id IS NULL"
USER_SCOPE = "profile_id IS NOT NULL"


class RuntimeSetting(SQLModel, table=True):
    """One overridden field, app-wide (`profile_id` NULL) or for one identity.

    A secret field keeps `value` NULL and its encrypted value in `secret`,
    with `key_version` naming the encryption key it was sealed with. Rows point
    at the profile's `id`, not its name, so a rename touches nothing; the
    merge of two identities moves them (`pincer.config.runtime._store.merge`).
    """

    __tablename__ = "pincer_settings"
    __table_args__ = (
        Index(
            "uq_settings_app_key",
            "key",
            unique=True,
            sqlite_where=sa.text(APP_SCOPE),
            postgresql_where=sa.text(APP_SCOPE),
        ),
        Index(
            "uq_settings_user_key",
            "profile_id",
            "key",
            unique=True,
            sqlite_where=sa.text(USER_SCOPE),
            postgresql_where=sa.text(USER_SCOPE),
        ),
    )

    id: str = Field(default=None, sa_column=Column(Uuid7(), primary_key=True, default=new_id))
    profile_id: str | None = Field(
        default=None,
        sa_column=Column(
            Uuid7(),
            ForeignKey("pincer_identity_profiles.id", ondelete="CASCADE", name="fk_settings_profile_id"),
        ),
    )
    key: str = Field(sa_column=Column(Text(), nullable=False))
    value: Any | None = Field(default=None, sa_column=Column(JsonbDocument))
    secret: str | None = Field(default=None, sa_column=Column(Text()))
    key_version: int | None = Field(default=None, sa_column=Column(Integer()))
    updated_at: str | None = Field(
        default=None, sa_column=Column(IsoText(), server_default=sa.text("CURRENT_TIMESTAMP"))
    )
    #: The identity name that last wrote the row, or the CLI/system actor.
    updated_by: str | None = Field(default=None, sa_column=Column(Text()))
