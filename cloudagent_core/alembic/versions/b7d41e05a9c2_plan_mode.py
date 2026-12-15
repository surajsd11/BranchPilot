"""plan mode: per-session approval gate + durable plans

Adds the three columns claude/plan-mode-plan.md needs on `sessions`.

`plans` is a JSONB array on the session row rather than a normalized
`plans`/`plan_steps` table pair on purpose: plans are always read whole,
only ever for one session, never queried across sessions, and never
joined. A two-table design would buy nothing here and cost two more
repositories. If per-step attribution ever needs real rows, promote it
then.

Existing sessions get `plan_mode = true` from the server default, which
is deliberate: the gate should apply to work started after this ships.
Sessions already in flight are all `plan_phase = 'researching'`, so the
first thing an in-flight agent will be asked to do is propose a plan --
correct behaviour, just visible.

Revision ID: b7d41e05a9c2
Revises: 54379e39ded1
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b7d41e05a9c2"
down_revision: Union[str, None] = "54379e39ded1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "sessions",
        sa.Column("plan_mode", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column(
        "sessions",
        sa.Column("plan_phase", sa.String(), nullable=False, server_default="researching"),
    )
    op.add_column(
        "sessions",
        sa.Column(
            "plans",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("sessions", "plans")
    op.drop_column("sessions", "plan_phase")
    op.drop_column("sessions", "plan_mode")
