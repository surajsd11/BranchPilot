"""
Retention for the event log (claude/NewArchitecture.md §4.5).

Time-range partitioning would have made archival a `DROP TABLE` on an old
partition. We chose hash-on-session instead -- because every read is
`WHERE session_id = ...` and because range partitioning would have forced
`created_at` into the primary key and stopped Postgres enforcing that `seq` is
unique per session (see migration 54379e39ded1). So archival is a delete rather
than a drop.

That is a much smaller loss than it sounds. The deletes here are *per session*,
and `session_id` is the partition key, so each one lands on exactly one
partition and rides its primary-key index -- which is the shape hash
partitioning makes cheap. What time partitioning would have saved is a bulk
delete across many sessions at once, and we do not need one: sessions are
bounded, so retention is naturally expressed per session anyway.

**Two retention windows, deliberately very different.**

`tool_outputs` holds untruncated tool output -- build logs, test runs. It is
the bulk of the bytes (§9.7's estimate is dominated by it), it is read only
when someone expands a tool card, and deleting it is *lossless for the
transcript*: `events.payload` still carries the head+tail-truncated content the
model actually saw. So it gets a short, on-by-default window.

`events` is the conversation itself. Deleting it deletes the session's history
-- that is a product decision about what users are promised, not an operational
one, so it is **off by default** and has to be turned on deliberately.
"""

import asyncio
import logging

from cloudagent_core.db.session import db_session_scope
from sqlalchemy import text

logger = logging.getLogger(__name__)

# Only genuinely finished sessions are eligible. `idle` and `blocked` look
# dormant but are both resumable -- a user can come back to either -- and
# reaping a session someone was about to continue would be the worst kind of
# bug to find in production.
TERMINAL_STATUSES = ("done", "failed")


class EventRetention:
    def __init__(
        self,
        session_factory,
        *,
        tool_output_retention_days: int,
        event_retention_days: int,
        sessions_per_tick: int = 100,
        interval_seconds: float = 3600.0,
    ) -> None:
        self._session_factory = session_factory
        self._tool_output_days = tool_output_retention_days
        self._event_days = event_retention_days
        self._sessions_per_tick = sessions_per_tick
        self._interval = interval_seconds

    async def run_forever(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self.sweep_once()
            except Exception:
                # A bad tick must not end retention for the life of the
                # process -- same reasoning as every other background sweep
                # in this codebase.
                logger.exception("event retention tick failed")

    async def sweep_once(self) -> tuple[int, int]:
        """Returns (tool_output rows deleted, event rows deleted)."""
        tool_outputs = await self._purge_tool_outputs()
        events = await self._purge_events()
        if tool_outputs or events:
            logger.info(
                "event retention: deleted %d tool_output row(s) and %d event row(s)", tool_outputs, events
            )
        return tool_outputs, events

    async def _purge_tool_outputs(self) -> int:
        if self._tool_output_days <= 0:
            return 0
        return await self._delete_for_expired_sessions("tool_outputs", self._tool_output_days)

    async def _purge_events(self) -> int:
        if self._event_days <= 0:
            return 0  # off by default -- see the module docstring
        return await self._delete_for_expired_sessions("events", self._event_days)

    async def _delete_for_expired_sessions(self, table: str, older_than_days: int) -> int:
        """Delete one bounded batch of sessions' rows.

        Bounded on purpose. An unbounded `DELETE ... WHERE session_id IN
        (everything old)` would take a very large number of row locks in one
        transaction the first time it ran against a real backlog, and hold them
        for the duration. Capping at `sessions_per_tick` keeps every
        transaction short; the backlog drains over successive ticks instead of
        in one long stall.

        The `EXISTS` is what makes those successive ticks actually *progress*.
        Selecting purely on session age would re-pick the same oldest sessions
        every tick once their rows were gone, deleting nothing forever while a
        real backlog sat untouched behind them. Restricting the batch to
        sessions that still have rows in this table guarantees each tick
        removes something -- and it rides the target table's primary key, whose
        leading column is `session_id`.
        """
        # `table` is never user input -- it is one of two literals chosen by
        # the caller above -- but the interpolation is worth being explicit
        # about, since the rest of this codebase parameterises everything.
        assert table in ("events", "tool_outputs")
        async with db_session_scope(self._session_factory) as db:
            result = await db.execute(
                text(
                    f"""
                    DELETE FROM {table} AS target
                     USING (
                           SELECT s.id FROM sessions s
                            WHERE s.status = ANY(:terminal_statuses)
                              AND s.updated_at < now() - make_interval(days => :older_than_days)
                              AND EXISTS (SELECT 1 FROM {table} r WHERE r.session_id = s.id)
                            ORDER BY s.updated_at
                            LIMIT :limit
                     ) AS expired
                     WHERE target.session_id = expired.id
                    """
                ),
                {
                    "terminal_statuses": list(TERMINAL_STATUSES),
                    "older_than_days": older_than_days,
                    "limit": self._sessions_per_tick,
                },
            )
            return result.rowcount
