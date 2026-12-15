"""
SessionBroker + the SSE connection sequence (claude/NewArchitecture.md §6.2,
§6.4).

Fakes Redis rather than using a real one -- the properties worth asserting here
are all about *our* refcounting, ordering and backpressure, not about Redis's
behaviour. The one thing a fake makes easy and a real Redis makes nearly
impossible is deterministically driving the attach/detach interleaving in
`test_concurrent_attach_and_detach...`, which is the actual bug this design is
prone to.
"""

import asyncio
import json
import uuid

import pytest

from app.events.session_broker import CLOSE, SessionBroker, channel_for
from app.events.sse import format_event, parse_last_event_id, stream_session_events


class _FakePubSub:
    """Records subscribe/unsubscribe calls and lets a test push messages.

    Deliberately models one piece of redis-py behaviour that a more forgiving
    fake would hide, and did: **`get_message()` raises if nothing has ever been
    subscribed.** redis-py does not open the pub/sub connection until the first
    `subscribe()`, so calling `get_message()` before that is a `RuntimeError`,
    not an empty poll. An earlier version of this fake simply returned `None`,
    which let a bug ship where the reader -- started with the process, long
    before any browser attaches -- span on that error once a second from boot
    until the first tab opened.
    """

    def __init__(self) -> None:
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self.fail_next_read = False
        self.connected = False  # flips on the first subscribe(), like redis-py
        # Set to yield control inside subscribe(), so a test can interleave a
        # second caller exactly where the real await point is.
        self.subscribe_hook = None

    async def subscribe(self, *channels: str) -> None:
        if self.subscribe_hook is not None:
            await self.subscribe_hook()
        self.subscribed.extend(channels)
        self.connected = True

    async def unsubscribe(self, *channels: str) -> None:
        self.unsubscribed.extend(channels)

    async def get_message(self, ignore_subscribe_messages: bool = False, timeout: float = 0.0):
        if not self.connected:
            raise RuntimeError("pubsub connection not set: did you forget to call subscribe() or psubscribe()?")
        if self.fail_next_read:
            self.fail_next_read = False
            raise ConnectionError("redis went away")
        try:
            return await asyncio.wait_for(self.inbox.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    async def aclose(self) -> None:
        self.closed = True


class _FakeRedis:
    def __init__(self, pubsub: _FakePubSub) -> None:
        self._pubsub = pubsub

    def pubsub(self) -> _FakePubSub:
        return self._pubsub


def _broker() -> tuple[SessionBroker, _FakePubSub]:
    pubsub = _FakePubSub()
    return SessionBroker(_FakeRedis(pubsub)), pubsub


def _publish(pubsub: _FakePubSub, session_id: uuid.UUID, data: str) -> None:
    pubsub.inbox.put_nowait({"channel": channel_for(session_id), "data": data})


# --------------------------------------------------------------------------
# Refcounting
# --------------------------------------------------------------------------


async def test_two_tabs_on_one_session_share_a_single_subscription():
    """The whole point: Redis connection *and* channel count track pods, not
    tabs."""
    broker, pubsub = _broker()
    session_id = uuid.uuid4()

    first = await broker.attach(session_id)
    second = await broker.attach(session_id)

    assert pubsub.subscribed == [channel_for(session_id)]
    assert broker.channel_count == 1

    await broker.detach(session_id, first)
    assert pubsub.unsubscribed == [], "a subscription must survive while anyone is still watching"

    await broker.detach(session_id, second)
    assert pubsub.unsubscribed == [channel_for(session_id)]
    assert broker.channel_count == 0


async def test_concurrent_attach_and_detach_do_not_race():
    """The bug this design is most prone to.

    `await subscribe(...)` is a suspension point, so without the lock a second
    attacher can slip in while the first is mid-subscribe, see a set that
    already exists, and skip subscribing -- ending up subscribed to nothing.
    The hook yields control at exactly that await.
    """
    broker, pubsub = _broker()
    session_id = uuid.uuid4()

    async def yield_control() -> None:
        await asyncio.sleep(0)

    pubsub.subscribe_hook = yield_control

    subscribers = await asyncio.gather(*(broker.attach(session_id) for _ in range(5)))

    assert pubsub.subscribed == [channel_for(session_id)], "exactly one SUBSCRIBE for five tabs"
    assert broker.channel_count == 1

    await asyncio.gather(*(broker.detach(session_id, s) for s in subscribers))
    assert pubsub.unsubscribed == [channel_for(session_id)], "exactly one UNSUBSCRIBE"
    assert broker.channel_count == 0


async def test_separate_sessions_get_separate_channels():
    broker, pubsub = _broker()
    a, b = uuid.uuid4(), uuid.uuid4()
    await broker.attach(a)
    await broker.attach(b)
    assert set(pubsub.subscribed) == {channel_for(a), channel_for(b)}
    assert broker.channel_count == 2


# --------------------------------------------------------------------------
# Fan-out and backpressure
# --------------------------------------------------------------------------


async def test_fan_out_reaches_every_subscriber_of_that_session_only():
    broker, pubsub = _broker()
    watched, other = uuid.uuid4(), uuid.uuid4()
    a = await broker.attach(watched)
    b = await broker.attach(watched)
    c = await broker.attach(other)

    reader = asyncio.create_task(broker.run())
    _publish(pubsub, watched, '{"type":"text_delta"}')
    await asyncio.sleep(0.05)
    reader.cancel()

    assert a.queue.get_nowait() == '{"type":"text_delta"}'
    assert b.queue.get_nowait() == '{"type":"text_delta"}'
    assert c.queue.empty()


async def test_a_slow_subscriber_is_dropped_and_never_blocks_the_others():
    """Head-of-line blocking is the failure mode multiplexing introduces: one
    wedged browser must not stall every session on the pod. So the slow client
    is dropped -- recoverable, because it reconnects and backfills -- rather
    than the reader awaiting it."""
    broker, pubsub = _broker()
    session_id = uuid.uuid4()
    slow = await broker.attach(session_id)
    healthy = await broker.attach(session_id)

    reader = asyncio.create_task(broker.run())
    for i in range(400):  # comfortably past _MAX_PENDING
        _publish(pubsub, session_id, f'{{"n":{i}}}')
        if i % 50 == 0:
            await asyncio.sleep(0)
            # the healthy consumer keeps draining; the slow one never does
            while not healthy.queue.empty():
                healthy.queue.get_nowait()
    await asyncio.sleep(0.1)
    reader.cancel()

    assert slow.dropped is True
    assert healthy.dropped is False, "a healthy consumer must not be punished for a slow neighbour"
    # The dropped subscriber was woken so its stream can end.
    assert CLOSE in list(slow.queue._queue)


async def test_reader_resubscribes_after_a_connection_failure():
    """redis-py restores the socket, not the subscriptions. Without this, every
    stream on the pod goes silent with no error -- the SSE connections stay
    open, so nobody notices."""
    broker, pubsub = _broker()
    session_id = uuid.uuid4()
    await broker.attach(session_id)
    pubsub.subscribed.clear()
    pubsub.fail_next_read = True

    reader = asyncio.create_task(broker.run())
    await asyncio.sleep(0.05)
    reader.cancel()

    assert pubsub.subscribed == [channel_for(session_id)]


async def test_close_wakes_every_subscriber():
    broker, pubsub = _broker()
    session_id = uuid.uuid4()
    subscriber = await broker.attach(session_id)

    await broker.close()

    assert subscriber.queue.get_nowait() is CLOSE
    assert pubsub.closed is True


# --------------------------------------------------------------------------
# The SSE connection sequence
# --------------------------------------------------------------------------


def test_parse_last_event_id_treats_junk_as_start_from_scratch():
    assert parse_last_event_id("42") == 42
    assert parse_last_event_id(None) == 0
    assert parse_last_event_id("") == 0
    assert parse_last_event_id("not-a-number") == 0
    assert parse_last_event_id("-5") == 0


def test_only_durable_events_carry_an_id_line():
    """`id:` sets the browser's next `Last-Event-ID`. Tagging an ephemeral
    delta with one would make a reconnect ask the log for a seq that does not
    exist."""
    assert format_event('{"a":1}', seq=7) == 'id: 7\ndata: {"a":1}\n\n'
    assert format_event('{"a":1}') == 'data: {"a":1}\n\n'


class _FakeEventRepo:
    def __init__(self, events):
        self._events = events

    async def events_after(self, session_id, after_seq, limit=1000):
        return [e for e in self._events if e.seq > after_seq]


async def _collect(agen, count, timeout=1.0):
    out = []
    for _ in range(count):
        out.append(await asyncio.wait_for(agen.__anext__(), timeout))
    return out


async def test_stream_backfills_then_dedupes_the_live_tail(monkeypatch):
    """Steps 2-5 of the connection sequence in one go, including the dedupe
    that stops a browser seeing an event twice when the buffer overlaps the
    backfill."""
    from types import SimpleNamespace

    import app.events.sse as sse

    broker, pubsub = _broker()
    session_id = uuid.uuid4()
    stored = [
        SimpleNamespace(seq=5, type="assistant_msg", payload=[{"type": "text", "text": "five"}]),
        SimpleNamespace(seq=6, type="tool_result", payload=[{"type": "tool_result"}]),
    ]

    class _Scope:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(sse, "db_session_scope", lambda factory: _Scope())
    monkeypatch.setattr(sse, "EventRepository", lambda db: _FakeEventRepo(stored))

    agen = stream_session_events(broker, object(), session_id, last_event_id=4)
    backfilled = await _collect(agen, 2)

    assert backfilled[0].startswith("id: 5\n")
    assert backfilled[1].startswith("id: 6\n")

    reader = asyncio.create_task(broker.run())
    # seq 6 was already delivered by the backfill; seq 7 is genuinely new.
    _publish(pubsub, session_id, json.dumps({"type": "assistant_msg", "seq": 6}))
    _publish(pubsub, session_id, json.dumps({"type": "text_delta", "text": "hi"}))
    _publish(pubsub, session_id, json.dumps({"type": "assistant_msg", "seq": 7}))

    live = await _collect(agen, 2)
    reader.cancel()
    await agen.aclose()

    assert "text_delta" in live[0]
    assert not live[0].startswith("id:"), "ephemeral events must not advance Last-Event-ID"
    assert live[1].startswith("id: 7\n")


async def test_stream_emits_keepalives_while_idle(monkeypatch):
    from types import SimpleNamespace  # noqa: F401

    import app.events.sse as sse

    broker, _ = _broker()

    class _Scope:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(sse, "db_session_scope", lambda factory: _Scope())
    monkeypatch.setattr(sse, "EventRepository", lambda db: _FakeEventRepo([]))
    monkeypatch.setattr(sse, "KEEPALIVE_INTERVAL", 0.01)

    agen = stream_session_events(broker, object(), uuid.uuid4(), last_event_id=0)
    frames = await _collect(agen, 3)
    await agen.aclose()

    assert frames == [": keepalive\n\n"] * 3, "repeated silence must keep producing keepalives"


async def test_stream_ends_cleanly_when_the_broker_drops_it(monkeypatch):
    import app.events.sse as sse

    broker, _ = _broker()
    session_id = uuid.uuid4()

    class _Scope:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(sse, "db_session_scope", lambda factory: _Scope())
    monkeypatch.setattr(sse, "EventRepository", lambda db: _FakeEventRepo([]))

    agen = stream_session_events(broker, object(), session_id, last_event_id=0)
    # Start the generator so it attaches, then have the broker give up on it.
    task = asyncio.create_task(_collect(agen, 1))
    await asyncio.sleep(0.05)
    await broker.close()

    with pytest.raises(StopAsyncIteration):
        await task

    assert broker.channel_count == 0, "the stream must detach on its way out"


async def test_the_reader_waits_quietly_until_something_subscribes(caplog):
    """Regression test for a bug that reached a running backend.

    redis-py opens the pub/sub connection on the first `subscribe()`, so
    `get_message()` before that raises rather than returning nothing. The reader
    starts with the process, so on an idle backend -- no tabs open -- it hit
    that error, logged a traceback, slept a second, and did it again, from boot
    until someone opened a session.
    """
    broker, pubsub = _broker()

    reader = asyncio.create_task(broker.run())
    await asyncio.sleep(0.05)

    assert pubsub.subscribed == [], "nothing should be subscribed yet"
    assert "session broker reader failed" not in caplog.text, "an idle broker must not log errors"

    # ...and it must actually start reading once a client shows up.
    session_id = uuid.uuid4()
    subscriber = await broker.attach(session_id)
    _publish(pubsub, session_id, '{"type":"text_delta"}')
    await asyncio.sleep(0.05)
    reader.cancel()

    assert subscriber.queue.get_nowait() == '{"type":"text_delta"}'


async def test_the_reader_goes_back_to_waiting_when_the_last_tab_leaves():
    """The mirror case: dropping to zero subscribers must return the reader to
    a quiet wait rather than an error loop."""
    broker, pubsub = _broker()
    session_id = uuid.uuid4()
    subscriber = await broker.attach(session_id)

    reader = asyncio.create_task(broker.run())
    await asyncio.sleep(0.02)
    await broker.detach(session_id, subscriber)
    await asyncio.sleep(0.05)

    assert not reader.done(), "the reader should still be alive, just idle"
    reader.cancel()


async def test_close_wakes_a_reader_that_never_had_a_subscription():
    """Shutdown must not hang on a broker nothing ever attached to."""
    broker, _ = _broker()
    reader = asyncio.create_task(broker.run())
    await asyncio.sleep(0.02)

    await broker.close()
    await asyncio.wait_for(reader, timeout=1.0)  # returns rather than hanging
