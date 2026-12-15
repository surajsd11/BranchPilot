"""
Backend's half of the `events` log (claude/NewArchitecture.md §5.1, §6.2).

Backend only ever does two things with the log, and neither of them involves
finding a worker:

- **Append the user's message and mark the session runnable.** That is the
  entire "send a message" path now. No owner lookup, no HTTP call to a
  specific agent_loop instance, no `SessionNotActive` -> resume -> refuse
  ladder. Some worker's claim poll will pick it up; which one is nobody's
  business.
- **Read events after a `seq`**, to backfill a reconnecting browser from its
  `Last-Event-ID`.

The append is guarded rather than unconditional. `running` is refused because
we deliberately do not support mid-turn interjection: a message appended while
a worker is mid-turn would be silently ignored until the next turn, since the
worker loaded its history at claim time. Better a visible 409 than a message
that vanishes.

`runnable` *is* accepted -- that is just the user typing twice before anyone
claimed the session, and appending is harmless because no worker has read the
log yet.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

# The states in which a user may add a message. See §4.3's state machine.
#
# `starting` is in here because backend still provisions the sandbox before
# appending the first message, so a freshly created row passes through it. The
# design doc anticipated `starting` disappearing entirely (with the claiming
# worker doing the provisioning) -- it has not, and until it does, leaving it
# out means the *first* message of every new session is silently rejected and
# the session sits in `starting` forever with an empty log. Which is exactly
# what happened.
#
# Semantically it belongs: a session in `starting` has no owner and no worker
# running a turn, so appending to it cannot race anything.
#
# `done` is here for the same class of reason, found the same way -- by it
# actually breaking. A session the agent finishes cleanly (message_user(DONE))
# is released as `done`, while one that merely comes to rest is `idle`. Leaving
# `done` out meant the *well-behaved* session was the un-resumable one, and
# "pick this session back up" silently 409'd on exactly the happy path.
# Operationally the two are identical here: both released ownership and tore
# down the sandbox, and resume provisions a fresh one either way.
#
# Only `running` is genuinely refused.
ACCEPTS_MESSAGES = ("starting", "idle", "blocked", "failed", "runnable", "done")


@dataclass
class StoredEvent:
    seq: int
    type: str
    payload: list[dict]


@dataclass
class ProjectedToolCall:
    """Shaped for `schemas.session.ToolCallResponse` (from_attributes)."""

    id: uuid.UUID
    tool_name: str
    tool_use_id: str
    input: dict
    output: dict | None
    status: str


@dataclass
class ProjectedMessage:
    """Shaped for `schemas.session.MessageResponse` (from_attributes), so the
    REST history contract -- and therefore the frontend -- is unchanged by the
    move to the event log."""

    id: uuid.UUID
    role: str
    content: list[dict]
    sequence_no: int
    created_at: datetime
    tool_calls: list[ProjectedToolCall]


# Deterministic ids derived from (session_id, seq) rather than random ones:
# the frontend uses `message.id` as a React key, so it has to be stable across
# refetches of the same history.
_MESSAGE_NAMESPACE = uuid.UUID("6f1d9a2e-1c4e-4a5b-9f3d-8c7b2a4e5d10")


def _stable_id(session_id: uuid.UUID, seq: int) -> uuid.UUID:
    return uuid.uuid5(_MESSAGE_NAMESPACE, f"{session_id}:{seq}")


# Built from ACCEPTS_MESSAGES rather than repeating the list, because the two
# had already drifted: the constant above said one thing, this SQL said
# another, and the SQL is what actually gates the write -- so the constant
# read like documentation while quietly documenting the wrong behaviour.
# Interpolation is safe here: these are module-level literals, never user
# input. (`payload` and `session_id` remain real bind parameters.)
_ACCEPTED_STATUS_SQL = ", ".join(f"'{status}'" for status in ACCEPTS_MESSAGES)

_APPEND_USER_MSG_SQL = (
    text(
        f"""
        WITH bump AS (
            UPDATE sessions
               SET seq = seq + 1, status = 'runnable', updated_at = now()
             WHERE id = :session_id
               AND status IN ({_ACCEPTED_STATUS_SQL})
            RETURNING seq
        )
        INSERT INTO events (session_id, seq, type, payload)
        SELECT :session_id, bump.seq, 'user_msg', :payload FROM bump
        RETURNING seq
        """
    ).bindparams(bindparam("payload", type_=JSONB))
)


class EventRepository:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def append_user_message(self, session_id: uuid.UUID, text_content: str) -> int | None:
        """Append a user message and mark the session runnable, atomically.

        Returns the new `seq`, or None if the session's status does not accept
        messages right now (the caller turns that into a 409). In practice the
        only refused status is `running`: a message appended mid-turn would be
        silently swallowed, because the worker loaded its history when it
        claimed the session.

        `done` is explicitly accepted. It used to be refused alongside
        `running`, which quietly broke resume on the *happy* path: a session
        the agent finished cleanly (message_user(DONE)) ends as `done`, while
        one that merely stopped ends as `idle` -- so the well-behaved session
        was the un-resumable one. `done` and `idle` are operationally
        identical here anyway: both released ownership and tore down the
        sandbox, and the resume path provisions a fresh one either way.

        The status check and the append share one statement on purpose. Doing
        them separately would leave a window where a worker claims the session
        between the check and the insert -- exactly the case that produces a
        silently-swallowed message.
        """
        result = await self._db.execute(
            _APPEND_USER_MSG_SQL,
            {"session_id": session_id, "payload": [{"type": "text", "text": text_content}]},
        )
        return result.scalar_one_or_none()

    async def events_after(self, session_id: uuid.UUID, after_seq: int, limit: int = 1000) -> list[StoredEvent]:
        """Everything durable that happened after `after_seq`, in order.

        This is the backfill half of the SSE connection sequence: the browser
        reconnects with `Last-Event-ID: N`, and these are the events it missed.
        A PK range scan on (session_id, seq), so it stays an index lookup
        however large the table grows.
        """
        result = await self._db.execute(
            text(
                """
                SELECT seq, type, payload FROM events
                 WHERE session_id = :session_id AND seq > :after_seq
                 ORDER BY seq
                 LIMIT :limit
                """
            ),
            {"session_id": session_id, "after_seq": after_seq, "limit": limit},
        )
        return [StoredEvent(seq=row.seq, type=row.type, payload=row.payload) for row in result]

    async def latest_seq(self, session_id: uuid.UUID) -> int:
        """The session's current high-water mark -- what a browser connecting
        with no `Last-Event-ID` starts from if it does not want the whole
        history replayed."""
        result = await self._db.execute(
            text("SELECT seq FROM sessions WHERE id = :session_id"),
            {"session_id": session_id},
        )
        return result.scalar_one_or_none() or 0

    async def list_messages(self, session_id: uuid.UUID) -> list[ProjectedMessage]:
        """Project the event log into the chat-history shape the REST endpoint
        has always returned.

        Note this is a *different* projection from
        `agent_loop`'s `EventRepository.load_history`, deliberately, and the
        difference is the whole reason both exist. The LLM needs every
        `tool_result` as its own message, in order, or the tool_use/tool_result
        pairing breaks. A reader needs the opposite: tool results are not chat
        bubbles, they are the outcome *attached to* the tool card inside the
        assistant message that requested them.

        So the same rows serve both -- one shape, two consumers, no
        backend-side flattening -- exactly the pattern already documented on
        `MessageResponse.content`.
        """
        result = await self._db.execute(
            text(
                """
                SELECT seq, type, payload, tool_name, created_at
                  FROM events
                 WHERE session_id = :session_id
                 ORDER BY seq
                """
            ),
            {"session_id": session_id},
        )
        rows = list(result)

        # Index every result by the tool_use it answers, so an assistant
        # message can be assembled in one pass regardless of how far away its
        # results ended up.
        results_by_use_id: dict[str, dict] = {}
        for row in rows:
            if row.type != "tool_result":
                continue
            for block in row.payload:
                if block.get("tool_use_id"):
                    results_by_use_id[block["tool_use_id"]] = {
                        "content": block.get("content"),
                        "is_error": bool(block.get("is_error")),
                        "tool_name": row.tool_name,
                    }

        messages: list[ProjectedMessage] = []
        for row in rows:
            if row.type == "tool_result":
                continue  # folded into the assistant message that asked for it
            tool_calls = []
            for block in row.payload:
                if block.get("type") != "tool_use":
                    continue
                answered = results_by_use_id.get(block.get("id"))
                tool_calls.append(
                    ProjectedToolCall(
                        id=_stable_id(session_id, row.seq),
                        tool_name=block.get("name") or (answered or {}).get("tool_name") or "",
                        tool_use_id=block.get("id", ""),
                        input=block.get("input") or {},
                        output={"content": answered["content"]} if answered else None,
                        # No result yet means the call was in flight when its
                        # worker died -- the same fact the old `tool_calls`
                        # table stored as a `pending` row, here derived rather
                        # than written.
                        status=("error" if answered["is_error"] else "success") if answered else "pending",
                    )
                )
            messages.append(
                ProjectedMessage(
                    id=_stable_id(session_id, row.seq),
                    role="user" if row.type == "user_msg" else "assistant",
                    content=row.payload,
                    sequence_no=row.seq,
                    created_at=row.created_at,
                    tool_calls=tool_calls,
                )
            )
        return messages
