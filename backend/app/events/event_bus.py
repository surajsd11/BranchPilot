"""
EventBus: the Observer-pattern piece of this service. Agent Loop
publishes to a per-session Redis channel as it works; each open browser
tab that hit `GET /api/sessions/{id}/events` gets its own independent
subscription fed by that same channel -- they don't know about each
other, and EventBus doesn't know how many subscribers exist at once.
"""

import uuid
from collections.abc import AsyncIterator

from redis.asyncio import Redis

# How long to wait for a published event before sending a no-op keepalive
# instead (claude/bugs/bug.md #5) -- long silences (the agent mid-turn on a
# slow LLM call) would otherwise leave the connection sending nothing for
# minutes, which some intermediate proxies/load balancers treat as dead and
# kill outright. `EventSource` already auto-reconnects on that, so this
# isn't a functional bug -- but avoidable reconnect churn matters more as
# concurrency grows, so keep the connection visibly alive instead.
_KEEPALIVE_INTERVAL = 15.0  # seconds


class EventBus:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def subscribe(self, session_id: uuid.UUID) -> AsyncIterator[str]:
        """An async generator -- calling this doesn't run any code yet, it
        returns an iterator that runs a step at a time as something
        consumes it. FastAPI's StreamingResponse (see routers/events.py)
        is that consumer: it pulls one `yield`ed chunk at a time and
        writes it straight to the open HTTP connection.
        """
        channel = f"session:{session_id}:events"
        pubsub = self._redis.pubsub()
        await pubsub.subscribe(channel)
        try:
            while True:
                # `get_message(timeout=...)` -- not `wait_for` around
                # `pubsub.listen()`'s async generator, which was tried
                # first and confirmed broken: cancelling a generator's
                # in-flight `__anext__()` on timeout permanently closes
                # it, so every call after the first timeout raises
                # StopAsyncIteration instead of ever resuming. This is a
                # plain coroutine redis-py itself provides for exactly
                # this poll-with-a-timeout use, safe to call again and
                # again after returning `None`. `ignore_subscribe_messages`
                # makes it return `None` for the subscribe-confirmation
                # event too, same thing `message["type"] != "message"`
                # used to filter manually.
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=_KEEPALIVE_INTERVAL)
                if message is None:
                    # Valid SSE syntax -- a line starting with `:` is a
                    # comment, ignored by EventSource.onmessage, that
                    # exists purely to keep the wire from going silent.
                    yield ": keepalive\n\n"
                    continue
                data = message["data"]
                if isinstance(data, bytes):
                    data = data.decode("utf-8")
                # SSE wire format: a "data: ..." line followed by a blank
                # line. Anything else on the wire and browsers won't parse
                # it as an event at all.
                yield f"data: {data}\n\n"
        finally:
            # Runs when the generator is closed -- e.g. the browser tab
            # closes and FastAPI tears down the StreamingResponse. Without
            # this, the Redis subscription would leak for the lifetime of
            # the connection object.
            await pubsub.unsubscribe(channel)
