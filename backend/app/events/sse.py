"""
The SSE connection sequence (claude/NewArchitecture.md §6.1, §6.2).

Rule: **the log is the truth, pub/sub is a doorbell.** Redis pub/sub is
at-most-once -- a half-second reconnect (laptop sleep, wifi handoff, a
load-balancer recycling a connection, a deploy) silently drops whatever was
published during the gap. Today that produces a transcript with a hole in it
that neither side can detect. Here pub/sub only ever *signals*; `events` is
authoritative, and a reconnecting browser replays what it missed.

Order matters, and getting it wrong drops exactly one event under load:

  1. Browser connects with `Last-Event-ID: N` (the platform sends this
     automatically on reconnect).
  2. **Subscribe first** and buffer whatever arrives. Doing this after the read
     leaves a window in which a freshly-published event belongs to neither the
     backfill nor the live tail.
  3. Read events `seq > N` from Postgres and stream them.
  4. Flush the buffer, discarding anything already sent.
  5. Switch to live tail.

Only *durable* events carry an SSE `id:` line, because that line is what sets
the browser's next `Last-Event-ID`. Tagging an ephemeral `text_delta` with an
id would make a reconnect ask the log for a `seq` that does not exist. So
deltas, shell output and tool-status hints go out bare, and the browser's
cursor always points at a real row.

The corollary for the UI: an *unsealed* message bubble is discarded and rebuilt
on reconnect. `message_complete` already marks that seal boundary.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator

from cloudagent_core.db.session import db_session_scope

from app.events.session_broker import CLOSE, SessionBroker
from app.repositories.event_repository import EventRepository

logger = logging.getLogger(__name__)

# Long enough not to add meaningful traffic, short enough that proxies and
# load balancers don't decide a quiet stream is dead. `EventSource`
# auto-reconnects anyway, but avoidable reconnect churn costs a backfill query
# each time, and that cost scales with concurrency.
KEEPALIVE_INTERVAL = 15.0


def format_event(payload: str, *, seq: int | None = None) -> str:
    """One SSE frame. `data:` plus a blank line is the minimum a browser will
    parse; the optional `id:` is what advances `Last-Event-ID`."""
    prefix = f"id: {seq}\n" if seq is not None else ""
    return f"{prefix}data: {payload}\n\n"


def parse_last_event_id(raw: str | None) -> int:
    """`Last-Event-ID` is attacker-controllable and, on a first connection,
    absent. Anything unparseable means "start from the beginning" rather than
    an error -- a bad header should cost a full replay, not a broken stream."""
    if not raw:
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _seq_of(payload: str) -> int | None:
    """Durable events are published carrying the `seq` they were assigned, so
    the live tail can be de-duplicated against what backfill already sent.
    Ephemeral events have none."""
    try:
        decoded = json.loads(payload)
    except (TypeError, ValueError):
        return None
    seq = decoded.get("seq") if isinstance(decoded, dict) else None
    return seq if isinstance(seq, int) else None


async def stream_session_events(
    broker: SessionBroker,
    session_factory,
    session_id: uuid.UUID,
    last_event_id: int,
) -> AsyncIterator[str]:
    # Step 2 before step 3, deliberately: subscribing first means anything
    # published while we are reading Postgres lands in our queue rather than
    # falling between the two.
    subscriber = await broker.attach(session_id)
    try:
        highest_sent = last_event_id
        async with db_session_scope(session_factory) as db:
            missed = await EventRepository(db).events_after(session_id, last_event_id)
        for event in missed:
            highest_sent = event.seq
            yield format_event(
                json.dumps({"type": event.type, "payload": event.payload, "seq": event.seq}),
                seq=event.seq,
            )

        while True:
            try:
                # Safe here, and worth contrasting with the scar in the old
                # `EventBus`: that bug was `wait_for` around a *generator's*
                # `__anext__()`, which permanently closes the generator so
                # every later call raises StopAsyncIteration. `Queue.get()` is
                # a plain coroutine -- cancelling it just removes the waiter,
                # and CPython re-wakes the next getter.
                payload = await asyncio.wait_for(subscriber.queue.get(), timeout=KEEPALIVE_INTERVAL)
            except asyncio.TimeoutError:
                # An SSE comment: ignored by EventSource.onmessage, exists only
                # to keep the wire from going silent.
                yield ": keepalive\n\n"
                continue

            if payload is CLOSE:
                # We fell too far behind and the broker gave up on us, or the
                # process is shutting down. Ending the response is the right
                # move: the browser reconnects and backfills from the last id
                # we sent, so nothing is lost.
                return

            seq = _seq_of(payload)
            if seq is not None:
                if seq <= highest_sent:
                    continue  # step 4: already delivered by the backfill
                highest_sent = seq
            yield format_event(payload, seq=seq)
    finally:
        # Runs when the generator is closed -- which Starlette does on client
        # disconnect. That matters more than it sounds: SSE clients vanish by
        # dropping TCP far more often than they disconnect politely, and a
        # missed detach leaks a subscriber for the life of the process.
        await broker.detach(session_id, subscriber)
