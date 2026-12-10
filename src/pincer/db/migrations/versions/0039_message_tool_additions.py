"""Record the tools a message surfaced: `pincer_session_messages.tool_additions` (deferred tools).

On an Anthropic endpoint that takes mid-conversation tool changes, every tool is declared once and the ones
the tool selector picks reach the model through a system-role `tool_addition` message placed after the user
message (or tool results) they belong to. The addition messages are not stored: each message keeps the
names of the tools surfaced with it, and the request rebuilds them in place on every later request and after
a restart.

`tool_additions` is a nullable `json` document (`["name", ...]`, like `tool_calls`), NULL on every role but
a user message and a tool result: the table CHECK `ck_session_messages_tool_additions` says so, as the
other role fields' do (`models.sessions.ROLE_FIELDS`). Existing rows stay NULL: they surfaced nothing, and
the next turn of such a conversation surfaces its whole list in one addition. SQLite takes the column and
the CHECK through a rebuild of the table (it cannot add a constraint), Postgres through `ALTER TABLE`.

The downgrade drops the column and the CHECK, and with them the records: the code before this revision never
reads them, and a conversation that deferred tools sends its list in full on the older code. No row is lost.

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-05
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from pincer.db.migration_helpers import drop_stale_batch_table, hold_transaction
from pincer.db.types import JsonDocument

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None

MESSAGES = "pincer_session_messages"
COLUMN = "tool_additions"
CHECK = "ck_session_messages_tool_additions"
#: The roles that can have the column, a frozen copy of what `models.sessions.ROLE_FIELDS` says of it
#: (a test holds the two equal).
ROLES = ("user", "tool_result")
_CONDITION = f"role IN ({', '.join(f"'{role}'" for role in ROLES)}) OR {COLUMN} IS NULL"


def upgrade() -> None:
    bind = op.get_bind()
    hold_transaction(bind)
    if bind.dialect.name == "postgresql":
        op.add_column(MESSAGES, sa.Column(COLUMN, JsonDocument))
        op.create_check_constraint(CHECK, MESSAGES, _CONDITION)
    else:
        drop_stale_batch_table(MESSAGES)
        with op.batch_alter_table(MESSAGES, recreate="always") as batch:
            batch.add_column(sa.Column(COLUMN, JsonDocument))
            batch.create_check_constraint(CHECK, _CONDITION)


def downgrade() -> None:
    bind = op.get_bind()
    hold_transaction(bind)
    if bind.dialect.name == "postgresql":
        op.drop_constraint(CHECK, MESSAGES, type_="check")
        op.drop_column(MESSAGES, COLUMN)
    else:
        drop_stale_batch_table(MESSAGES)
        with op.batch_alter_table(MESSAGES, recreate="always") as batch:
            batch.drop_constraint(CHECK, type_="check")
            batch.drop_column(COLUMN)
