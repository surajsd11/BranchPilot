"""partition events and tool_outputs by session hash

claude/NewArchitecture.md §4.5. Done now, while both tables are effectively
empty, because converting a plain table to a partitioned one requires rewriting
every row -- free today, an outage at the scale that makes it necessary
(§9.7 puts the log at 34-190M rows/day at 10k users).

**Why HASH (session_id) and not RANGE (created_at).** Two independent reasons,
either of which would decide it on its own:

1. *Pruning.* Every read against these tables is `WHERE session_id = :id` --
   SSE backfill, `load_history`, `list_messages`, `unmatched_tool_use_ids`.
   Not one of them carries a time predicate. Under time partitioning every
   backfill would scan every partition; under session hash each touches exactly
   one.

2. *The primary key.* Postgres requires the partition key to be a subset of
   every unique constraint, and our PK is `(session_id, seq)`. `session_id`
   already satisfies that. Partitioning by `created_at` would force the PK to
   become `(session_id, seq, created_at)` -- which stops the database enforcing
   that `seq` is unique per session. That guarantee is not incidental: `seq` is
   the SSE event id a browser reconnects with, the ordering guarantee, and the
   fencing sequence. Trading it for archival convenience would be a bad deal.

**On archival**, which is what time partitioning would have bought: it is
handled instead by deleting terminal sessions' rows on a retention sweep
(`backend/app/services/event_retention.py`). Those deletes are per-session and
land on exactly one partition, which is precisely the shape hash partitioning
makes cheap.

**16 partitions**: a power of two (so a future split is a clean doubling), few
enough that planning stays trivial, and enough that no single partition holds
more than ~6% of the table. Since every query prunes to one partition by
equality on `session_id`, the partition count costs essentially nothing at
plan time.

Revision ID: 54379e39ded1
Revises: 1c28ff83752d
Create Date: 2026-09-03
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "54379e39ded1"
down_revision: Union[str, None] = "1c28ff83752d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PARTITIONS = 16


def _repartition(table: str, create_sql: str, columns: str) -> None:
    """Rename aside, recreate partitioned, copy, drop.

    `INSERT ... SELECT` rather than a rename-and-attach: an existing plain
    table cannot be attached as a partition of a hash-partitioned parent
    (its rows would have to satisfy the hash constraint, which they do not by
    construction). Copying is fine here precisely because we are doing this
    while the tables are empty.
    """
    op.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
    op.execute(create_sql)
    for remainder in range(PARTITIONS):
        op.execute(
            f"CREATE TABLE {table}_p{remainder} PARTITION OF {table} "
            f"FOR VALUES WITH (MODULUS {PARTITIONS}, REMAINDER {remainder})"
        )
    op.execute(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM {table}_old")
    op.execute(f"DROP TABLE {table}_old")


def upgrade() -> None:
    _repartition(
        "events",
        """
        CREATE TABLE events (
            session_id  uuid        NOT NULL REFERENCES sessions(id),
            seq         bigint      NOT NULL,
            type        varchar     NOT NULL,
            payload     jsonb       NOT NULL,
            tool_name   varchar,
            started_at  timestamptz,
            finished_at timestamptz,
            created_at  timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (session_id, seq)
        ) PARTITION BY HASH (session_id)
        """,
        "session_id, seq, type, payload, tool_name, started_at, finished_at, created_at",
    )
    _repartition(
        "tool_outputs",
        """
        CREATE TABLE tool_outputs (
            session_id uuid   NOT NULL REFERENCES sessions(id),
            seq        bigint NOT NULL,
            content    text   NOT NULL,
            PRIMARY KEY (session_id, seq)
        ) PARTITION BY HASH (session_id)
        """,
        "session_id, seq, content",
    )
    # Supports the retention sweep's "everything for these finished sessions"
    # delete without making it scan a partition. Deliberately not on
    # `tool_outputs`, whose PK already leads with session_id and which is only
    # ever deleted by the same session-scoped predicate.
    op.execute("CREATE INDEX ix_events_session_created ON events (session_id, created_at)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_events_session_created")
    for table, create_sql, columns in (
        (
            "events",
            """
            CREATE TABLE events (
                session_id  uuid        NOT NULL REFERENCES sessions(id),
                seq         bigint      NOT NULL,
                type        varchar     NOT NULL,
                payload     jsonb       NOT NULL,
                tool_name   varchar,
                started_at  timestamptz,
                finished_at timestamptz,
                created_at  timestamptz NOT NULL DEFAULT now(),
                PRIMARY KEY (session_id, seq)
            )
            """,
            "session_id, seq, type, payload, tool_name, started_at, finished_at, created_at",
        ),
        (
            "tool_outputs",
            """
            CREATE TABLE tool_outputs (
                session_id uuid   NOT NULL REFERENCES sessions(id),
                seq        bigint NOT NULL,
                content    text   NOT NULL,
                PRIMARY KEY (session_id, seq)
            )
            """,
            "session_id, seq, content",
        ),
    ):
        op.execute(f"ALTER TABLE {table} RENAME TO {table}_part")
        op.execute(create_sql)
        op.execute(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM {table}_part")
        op.execute(f"DROP TABLE {table}_part")
