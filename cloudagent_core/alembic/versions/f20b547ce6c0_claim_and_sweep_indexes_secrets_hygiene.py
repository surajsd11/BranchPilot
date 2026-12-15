"""claim/sweep partial indexes + secrets hygiene

Three fixes from claude/Bugs/DB_bugs.md, all cheapest now:

- #4: `ix_sessions_running_lease`. The claim query's
  `status = 'runnable' OR (status = 'running' AND lease_until < now())`
  could not use `ix_sessions_runnable` at all, because nothing indexed the
  second branch, so the hottest query in the system seq-scanned every
  session ever created. With both partial indexes it is a BitmapOr
  (measured 6.9ms -> 0.07ms at 100k sessions).
- #8: `ix_sandboxes_expiring`. Same defect on the sandbox sweep, which had
  no usable index at all.
- #11: `secrets.encrypted_value` -> `value`, plus UNIQUE (repo_id, name).
  The column was never encrypted by anything, and the table is empty in
  every environment (nothing writes it), so both are free today and a
  data migration later.

Plain CREATE INDEX rather than CONCURRENTLY: both indexes are partial over
a handful of live rows, the tables are small, and CONCURRENTLY cannot run
inside the transaction Alembic wraps each migration in.

Revision ID: f20b547ce6c0
Revises: b7d41e05a9c2
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f20b547ce6c0"
down_revision: Union[str, None] = "b7d41e05a9c2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_sessions_running_lease",
        "sessions",
        ["lease_until"],
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index(
        "ix_sandboxes_expiring",
        "sandboxes",
        ["expires_at"],
        postgresql_where=sa.text("terminated_at IS NULL"),
    )
    op.alter_column("secrets", "encrypted_value", new_column_name="value")
    op.create_unique_constraint("uq_secrets_repo_id_name", "secrets", ["repo_id", "name"])


def downgrade() -> None:
    op.drop_constraint("uq_secrets_repo_id_name", "secrets", type_="unique")
    op.alter_column("secrets", "value", new_column_name="encrypted_value")
    op.drop_index("ix_sandboxes_expiring", table_name="sandboxes")
    op.drop_index("ix_sessions_running_lease", table_name="sessions")
