"""Runtime settings: `pincer_settings` and `pincer_identity_profiles.is_admin` (issue #500).

`pincer_settings` holds the app-level (`profile_id` NULL) and per-identity overrides of the settings described in
code by `pincer.config.runtime`, one row per overridden field. Two partial unique indexes keep one app row per
key and one row per key for each identity; a secret field's value is encrypted into `secret` and `value` stays
NULL. Rows go with their identity (`ON DELETE CASCADE`).

`is_admin` marks the identities that may read and change the app-level settings. Every existing identity starts
as a non-admin: `pincer identity set <name> --admin` makes one.

The downgrade drops the table, and with it every stored override, and the column.

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-16
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from pincer.db.migration_helpers import hold_transaction
from pincer.db.types import JsonbDocument, Uuid7

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None

SETTINGS = "pincer_settings"
PROFILES = "pincer_identity_profiles"
APP_SCOPE = "profile_id IS NULL"
USER_SCOPE = "profile_id IS NOT NULL"
#: `UtcDateTime`'s DDL, spelled out: `op.create_table` renders the type decorator as a plain
#: `TIMESTAMP WITH TIME ZONE` (precision 6), not the `TIMESTAMP(3)` it declares.
_MILLISECONDS = sa.Text().with_variant(postgresql.TIMESTAMP(timezone=True, precision=3), "postgresql")


def upgrade() -> None:
    # One transaction on SQLite too, DDL included: a failure part-way leaves
    # nothing behind, so the retry at the next startup can run it again.
    hold_transaction(op.get_bind())
    with op.batch_alter_table(PROFILES) as batch:
        batch.add_column(sa.Column("is_admin", sa.Boolean(), server_default=sa.text("FALSE"), nullable=False))

    op.create_table(
        SETTINGS,
        sa.Column("id", Uuid7(), primary_key=True),
        sa.Column(
            "profile_id",
            Uuid7(),
            sa.ForeignKey(f"{PROFILES}.id", ondelete="CASCADE", name="fk_settings_profile_id"),
        ),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("value", JsonbDocument),
        sa.Column("secret", sa.Text()),
        sa.Column("key_version", sa.Integer()),
        sa.Column("updated_at", _MILLISECONDS, nullable=False),
        sa.Column("updated_by", sa.Text()),
    )
    op.create_index(
        "uq_settings_app_key",
        SETTINGS,
        ["key"],
        unique=True,
        postgresql_where=sa.text(APP_SCOPE),
        sqlite_where=sa.text(APP_SCOPE),
    )
    op.create_index(
        "uq_settings_user_key",
        SETTINGS,
        ["profile_id", "key"],
        unique=True,
        postgresql_where=sa.text(USER_SCOPE),
        sqlite_where=sa.text(USER_SCOPE),
    )


def downgrade() -> None:
    hold_transaction(op.get_bind())
    op.drop_index("uq_settings_user_key", table_name=SETTINGS)
    op.drop_index("uq_settings_app_key", table_name=SETTINGS)
    op.drop_table(SETTINGS)
    with op.batch_alter_table(PROFILES) as batch:
        batch.drop_column("is_admin")
