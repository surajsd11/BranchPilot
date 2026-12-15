"""
Data access for `events` -- the durable, append-only conversation log that
supersedes `messages` + `tool_calls` (claude/NewArchitecture.md §4.1, §5.4).

Two things here are load-bearing and easy to get subtly wrong:

**1. `seq` is allocated by the same statement that appends.** The CTE bumps
`sessions.seq` and the INSERT consumes the returned value, so the counter and
the row it names can never disagree -- and no concurrent appender can be handed
the same number, because the UPDATE takes a row lock on `sessions`. This also
replaces `MessageRepository`'s read-then-write (`SELECT max(sequence_no)+1`
followed by an INSERT), turning two round trips into one.

**2. Every append is fenced.** The `WHERE owner_id = ... AND owner_epoch = ...`
is the entire protection against the failure this architecture exists to fix:
worker A pauses long enough for its lease to expire, worker B claims the
session and starts running, then A wakes up and keeps writing. Redis could
never reject those writes because it is not in their path; Postgres is, and the
check costs nothing -- it is a WHERE clause on a write that was happening
anyway.

An append affecting zero rows therefore does not mean "retry harder", it means
**this worker no longer owns the session and must stop** -- hence
`SessionFenced` rather than a bool nobody remembers to check.
"""

import uuid
from datetime import datetime

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import SessionFenced

# `type` -> the role that type replays as when rebuilding LLM history.
# Tool results go back to the model as *user* messages; that is the provider
# convention every backend we support expects, and it is already the shape
# `ToolResult.as_tool_result_message()` produces today.
_ROLE_FOR_TYPE = {
    "user_msg": "user",
    "assistant_msg": "assistant",
    "tool_result": "user",
}

_APPEND_SQL = (
    text(
        """
        WITH bump AS (
            UPDATE sessions
               SET seq = seq + 1, updated_at = now()
             WHERE id = :session_id
               AND owner_id = :worker_id
               AND owner_epoch = :epoch
            RETURNING seq
        )
        INSERT INTO events (session_id, seq, type, payload, tool_name, started_at, finished_at)
        SELECT :session_id, bump.seq, :type, :payload, :tool_name, :started_at, :finished_at
          FROM bump
        RETURNING seq
        """
    )
    # asyncpg needs to be told this parameter is JSONB; without the explicit
    # bind type it tries to adapt a Python list as an array and fails.
    .bindparams(bindparam("payload", type_=JSONB))
)


class EventRepository:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def append(
        self,
        *,
        session_id: uuid.UUID,
        worker_id: str,
        epoch: int,
        type: str,
        payload: list[dict],
        tool_name: str | None = None,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
    ) -> int:
        """Append one durable event, returning its `seq`.

        Raises `SessionFenced` if this worker no longer owns the session at
        this epoch.
        """
        result = await self._db.execute(
            _APPEND_SQL,
            {
                "session_id": session_id,
                "worker_id": worker_id,
                "epoch": epoch,
                "type": type,
                "payload": payload,
                "tool_name": tool_name,
                "started_at": started_at,
                "finished_at": finished_at,
            },
        )
        seq = result.scalar_one_or_none()
        if seq is None:
            raise SessionFenced(
                f"session {session_id} is no longer owned by {worker_id} at epoch {epoch} -- append rejected"
            )
        return seq

    async def save_tool_output(self, *, session_id: uuid.UUID, seq: int, content: str) -> None:
        """The untruncated tool output, kept out of `events.payload`.

        `events` is on the SSE backfill read path now, so a megabyte build log
        stored inline would be dragged through every reconnect. This lands
        beside it, read only when someone expands the tool card.
        """
        await self._db.execute(
            text(
                """
                INSERT INTO tool_outputs (session_id, seq, content)
                VALUES (:session_id, :seq, :content)
                ON CONFLICT (session_id, seq) DO UPDATE SET content = EXCLUDED.content
                """
            ),
            {"session_id": session_id, "seq": seq, "content": content},
        )

    async def load_history(self, session_id: uuid.UUID) -> list[dict]:
        """Rebuild the LLM conversation history from the log.

        Note what is *absent* compared to `MessageRepository.load_history`:
        there is no synthesis step. That method has to fabricate every
        `tool_result` message back into place from the `tool_calls` table --
        because `messages` rows never contained them -- and get the pairing
        exactly right or the next LLM call hard-400s. Here each row already
        *is* one history message in the right order, so this is a straight
        projection.
        """
        result = await self._db.execute(
            text(
                """
                SELECT type, payload FROM events
                 WHERE session_id = :session_id
                 ORDER BY seq
                """
            ),
            {"session_id": session_id},
        )
        return [{"role": _ROLE_FOR_TYPE[row.type], "content": row.payload} for row in result]

    async def unmatched_tool_use_ids(self, session_id: uuid.UUID) -> list[str]:
        """`tool_use` blocks with no corresponding `tool_result` -- i.e. calls
        that were in flight when a worker died.

        This is why the design needs no `pending` row the way `tool_calls` has
        today: "what was running when we crashed" is derivable from the log
        rather than stored. The recovery path (§7.4) turns each of these into
        an explicit unknown-outcome `tool_result`, because models handle stated
        uncertainty fine and silent gaps badly.
        """
        result = await self._db.execute(
            text(
                """
                SELECT block ->> 'id' AS tool_use_id
                  FROM events e, jsonb_array_elements(e.payload) AS block
                 WHERE e.session_id = :session_id
                   AND e.type = 'assistant_msg'
                   AND block ->> 'type' = 'tool_use'
                   AND NOT EXISTS (
                       SELECT 1
                         FROM events r, jsonb_array_elements(r.payload) AS rblock
                        WHERE r.session_id = e.session_id
                          AND r.type = 'tool_result'
                          AND rblock ->> 'tool_use_id' = block ->> 'id'
                   )
                 ORDER BY e.seq
                """
            ),
            {"session_id": session_id},
        )
        return [row.tool_use_id for row in result]
