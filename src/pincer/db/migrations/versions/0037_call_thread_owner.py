"""Give a call thread an owner: `pincer_call_threads.owner_user_id` (issue #253).

The Pincer identity the matter belongs to: the user who placed the call that
opened the thread, or the registered caller whose call first claimed it. Every
memory note of the thread's calls is stored under it, so the owner's chat
recall finds them. Existing threads are not backfilled: their owner is ''
(none yet), and the next call with a known identity on the thread claims it.

The owner is a user named in text, so the table gains a nullable `profile_id`
beside it, as every such table has (0033/0034): a rename or merge of the
identity moves the thread with it.

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from pincer.db.migration_helpers import drop_stale_batch_table, hold_transaction

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None

THREADS = "pincer_call_threads"
PROFILES = "pincer_identity_profiles"
PROFILE_FK = "fk_call_threads_profile_id"
PROFILE_INDEX = f"ix_{THREADS}_profile_id"


def upgrade() -> None:
    bind = op.get_bind()
    hold_transaction(bind)
    if bind.dialect.name == "postgresql":
        op.add_column(THREADS, sa.Column("owner_user_id", sa.Text(), server_default=sa.text("''"), nullable=False))
        op.execute(
            f"ALTER TABLE {THREADS} ADD COLUMN profile_id uuid "
            f"CONSTRAINT {PROFILE_FK} REFERENCES {PROFILES}(id) ON DELETE SET NULL"
        )
    else:
        # A rebuild, not an ADD COLUMN: SQLite does not report the ON DELETE
        # of a foreign key declared on an added column (see 0033).
        drop_stale_batch_table(THREADS)
        with op.batch_alter_table(THREADS, recreate="always") as batch:
            batch.add_column(sa.Column("owner_user_id", sa.Text(), server_default=sa.text("''"), nullable=False))
            batch.add_column(sa.Column("profile_id", sa.Text(), nullable=True))
            batch.create_foreign_key(PROFILE_FK, PROFILES, ["profile_id"], ["id"], ondelete="SET NULL")
    op.create_index(PROFILE_INDEX, THREADS, ["profile_id"])


def downgrade() -> None:
    bind = op.get_bind()
    hold_transaction(bind)
    op.drop_index(PROFILE_INDEX, table_name=THREADS)
    if bind.dialect.name == "postgresql":
        op.execute(f"ALTER TABLE {THREADS} DROP COLUMN profile_id")
        op.drop_column(THREADS, "owner_user_id")
    else:
        drop_stale_batch_table(THREADS)
        with op.batch_alter_table(THREADS, recreate="always") as batch:
            batch.drop_constraint(PROFILE_FK, type_="foreignkey")
            batch.drop_column("profile_id")
            batch.drop_column("owner_user_id")
