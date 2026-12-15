"""
SessionBroker: one Redis subscriber connection per process, fanned out
in-process to every SSE stream (claude/NewArchitecture.md §6.4).

Replaces `EventBus`'s one-`pubsub()`-per-stream model. That model made Redis
connection count a function of *how many browser tabs are open* -- capped at
`redis_pubsub_max_connections` (500), which in turn forced ~20 backend
processes to serve 10k tabs, which in turn dragged in ~300 Postgres
connections. The Redis connection shape was creating the Postgres connection
problem. Here the count becomes **pod_count, not client_count**: one
subscribed connection can hold tens of thousands of channels.

Structurally this inverts the flow. Each stream used to *pull* from its own
connection; now one reader task *pushes* to many streams, so every stream gets
an `asyncio.Queue` as the push->pull adapter.

Three things here are load-bearing and easy to get wrong:

1. **The lock.** `await subscribe(...)` is a suspension point, so two tabs
   opening the same session can interleave: A creates the set and yields, B
   sees a set that exists and skips subscribing, and if A's subscribe fails B
   receives nothing forever. Detach is worse -- a last-detach `unsubscribe()`
   racing a new attach's `subscribe()` can reach Redis in either order. The
   lock is cheap because attach/detach happen once per tab, never per message.

2. **Bounded queues.** With a shared reader, `await`ing a slow client would
   stall *every session on this pod*. So `put_nowait`, and on overflow drop
   that client rather than blocking -- never drop messages, which would be a
   silent gap; drop the client, which is recoverable because it reconnects and
   backfills from `Last-Event-ID`. That recoverability is why this must not
   ship before backfill exists.

3. **Re-subscribe on reconnect.** redis-py restores the socket; it does not
   restore your subscriptions. A reader that dies and comes back without
   re-subscribing leaves every stream on the pod silent with no error, because
   the SSE connections stay open.
"""

import asyncio
import logging
import uuid
from typing import Final

from redis.asyncio import Redis

logger = logging.getLogger(__name__)

# How many undelivered messages one browser may fall behind by before we give
# up on it. Generous enough that an ordinary slow network never trips it, small
# enough that a genuinely wedged client can't pin unbounded memory.
_MAX_PENDING: Final = 256

# Sentinel pushed into a subscriber's queue to wake it for shutdown -- either
# because it fell too far behind, or because the process is closing.
CLOSE = object()

_CHANNEL_PREFIX: Final = "session:"
_CHANNEL_SUFFIX: Final = ":events"


def channel_for(session_id: uuid.UUID) -> str:
    return f"{_CHANNEL_PREFIX}{session_id}{_CHANNEL_SUFFIX}"


def _session_id_from_channel(channel: str | bytes) -> uuid.UUID | None:
    if isinstance(channel, bytes):
        channel = channel.decode()
    if not (channel.startswith(_CHANNEL_PREFIX) and channel.endswith(_CHANNEL_SUFFIX)):
        return None
    try:
        return uuid.UUID(channel[len(_CHANNEL_PREFIX) : -len(_CHANNEL_SUFFIX)])
    except ValueError:
        return None


class Subscriber:
    """One SSE stream's inbox."""

    __slots__ = ("queue", "dropped")

    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=_MAX_PENDING)
        self.dropped = False


class SessionBroker:
    def __init__(self, redis: Redis) -> None:
        # One dedicated subscriber for this process's whole lifetime. A
        # subscribed connection can't run other commands, so it costs a slot
        # permanently -- but exactly one slot, not one per tab.
        self._pubsub = redis.pubsub()
        self._subscribers: dict[uuid.UUID, set[Subscriber]] = {}
        self._lock = asyncio.Lock()
        self._closed = False
        # Gates the reader while nothing is subscribed. redis-py does not open
        # the pub/sub connection until the first `subscribe()`, and calling
        # `get_message()` before that raises RuntimeError rather than simply
        # returning nothing. Since this reader starts with the process -- long
        # before any browser attaches -- it would otherwise spin on that error
        # from boot until the first tab opened.
        self._has_subscriptions = asyncio.Event()

    async def attach(self, session_id: uuid.UUID) -> Subscriber:
        subscriber = Subscriber()
        async with self._lock:
            existing = self._subscribers.get(session_id)
            if existing is None:
                self._subscribers[session_id] = existing = set()
                await self._pubsub.subscribe(channel_for(session_id))
            existing.add(subscriber)
            self._has_subscriptions.set()
        return subscriber

    async def detach(self, session_id: uuid.UUID, subscriber: Subscriber) -> None:
        async with self._lock:
            existing = self._subscribers.get(session_id)
            if existing is None:
                return
            existing.discard(subscriber)
            if not existing:
                del self._subscribers[session_id]
                if not self._subscribers:
                    self._has_subscriptions.clear()
                if not self._closed:
                    await self._pubsub.unsubscribe(channel_for(session_id))

    async def run(self) -> None:
        """The single reader task. Supervised by whoever spawns it."""
        while not self._closed:
            if not self._subscribers:
                # Nothing to read, and no connection to read it from. Waiting
                # here rather than polling is what keeps an idle process quiet.
                await self._has_subscriptions.wait()
                continue
            try:
                message = await self._pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            except Exception:
                if self._closed:
                    return
                if not self._subscribers:
                    # The last subscriber detached while we were mid-call --
                    # ordinary, not a failure. Go back to waiting.
                    continue
                logger.exception("session broker reader failed; re-subscribing")
                await self._resubscribe_all()
                await asyncio.sleep(1.0)
                continue
            if message is None:
                continue
            session_id = _session_id_from_channel(message["channel"])
            if session_id is None:
                continue
            data = message["data"]
            if isinstance(data, bytes):
                data = data.decode("utf-8")
            self._fan_out(session_id, data)

    def _fan_out(self, session_id: uuid.UUID, data: str) -> None:
        """Deliberately synchronous and non-blocking: nothing in here may
        `await` on a consumer, or one wedged browser stalls every session this
        process is serving."""
        for subscriber in self._subscribers.get(session_id, ()):
            if subscriber.dropped:
                continue
            try:
                subscriber.queue.put_nowait(data)
            except asyncio.QueueFull:
                logger.warning("dropping an SSE subscriber for session %s: too far behind", session_id)
                self._drop(subscriber)

    @staticmethod
    def _drop(subscriber: Subscriber) -> None:
        subscriber.dropped = True
        # Make room, then wake the generator so it can close its response.
        # The client reconnects and backfills, so nothing is actually lost.
        try:
            subscriber.queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            subscriber.queue.put_nowait(CLOSE)
        except asyncio.QueueFull:  # pragma: no cover - we just made room
            pass

    async def _resubscribe_all(self) -> None:
        async with self._lock:
            channels = [channel_for(session_id) for session_id in self._subscribers]
        if channels:
            await self._pubsub.subscribe(*channels)

    async def close(self) -> None:
        self._closed = True
        # Wake the reader if it is parked waiting for a first subscription.
        self._has_subscriptions.set()
        async with self._lock:
            for subscribers in self._subscribers.values():
                for subscriber in subscribers:
                    self._drop(subscriber)
            self._subscribers.clear()
        try:
            await self._pubsub.aclose()
        except Exception:  # pragma: no cover - closing a never-opened pubsub
            logger.debug("session broker pubsub close failed", exc_info=True)

    @property
    def channel_count(self) -> int:
        """Observability: how many channels this pod's single connection is
        multiplexing."""
        return len(self._subscribers)
