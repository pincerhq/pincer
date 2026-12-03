"""Link an appointment call's redials to its first dial (issue #303).

Every redial is a new Twilio call with a SID of its own. `first_call_sid`
names the first dial on each redial's row ('' on a first dial), and
`redial_at` says when the next attempt is due (NULL when none is), stored when
that attempt is scheduled, whether or not the call's report is written yet. So
whoever waits for the first call's result can follow it through its redials.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-03
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from pincer.db.migration_helpers import hold_transaction
from pincer.db.types import IsoText

revision = "0038"
down_revision = "0037"
branch_labels = None
depends_on = None

ORIGINS = "pincer_call_origins"


def upgrade() -> None:
    hold_transaction(op.get_bind())
    op.add_column(ORIGINS, sa.Column("first_call_sid", sa.Text(), server_default=sa.text("''"), nullable=True))
    op.add_column(ORIGINS, sa.Column("redial_at", IsoText(), nullable=True))


def downgrade() -> None:
    hold_transaction(op.get_bind())
    op.drop_column(ORIGINS, "redial_at")
    op.drop_column(ORIGINS, "first_call_sid")
