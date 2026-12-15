"""routers/events.py + events/event_bus.py -- claude/bugs/bug.md #5.

Two things covered here, independent of a real DB/Redis:

1. `_authorize_stream` -- the auth + ownership check that replaced
   `Depends(get_approved_user)`/`Depends(get_session_service)` specifically so
   it can run inside one short-lived DB session instead of one held for the
   whole SSE stream. Exercised with a fake session/session-factory so no real
   Postgres is needed; also confirms `stream_events` never reaches
   `EventBus.subscribe` when authorization fails.
2. `EventBus.subscribe`'s keepalive loop. Worth its own coverage because the
   first implementation tried (`asyncio.wait_for` around `pubsub.listen()`'s
   async generator) looked reasonable but was actually broken: cancelling a
   generator's in-flight `__anext__()` on timeout permanently closes it, so
   the *second* keepalive timeout would have raised StopAsyncIteration and
   silently killed the stream instead of keeping it alive. Confirmed via a
   standalone repro before switching to `pubsub.get_message(timeout=...)`
   (a plain coroutine, safe to call again after returning `None`) --
   `test_subscribe_survives_multiple_consecutive_timeouts` below is the
   regression test for that specific failure mode.
"""

import uuid
from types import SimpleNamespace

import pytest
from cloudagent_core.db.models import Session, User
from fastapi import HTTPException

from app.events.event_bus import EventBus
from app.exceptions import PermissionDenied
from app.routers.events import _authorize_stream, stream_events


class _FakeAsyncSession:
    """Enough of AsyncSession's surface for UserRepository.get /
    SessionRepository.get (both just call `self._db.get(Model, id)`) plus
    db_session_scope's own commit/rollback calls."""

    def __init__(self, rows: dict) -> None:
        self._rows = rows
        self.committed = False
        self.rolled_back = False

    async def __aenter__(self) -> "_FakeAsyncSession":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def get(self, model, id):
        return self._rows.get((model, id))

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


def _fake_request(*, session: dict, rows: dict) -> SimpleNamespace:
    fake_db = _FakeAsyncSession(rows)
    session_factory = lambda: fake_db  # noqa: E731 -- db_session_scope just calls this once
    return SimpleNamespace(session=session, app=SimpleNamespace(state=SimpleNamespace(session_factory=session_factory))), fake_db


def _user(*, approved: bool) -> User:
    return User(id=uuid.uuid4(), github_user_id=1, github_login="alice", approved=approved)


def _session_for(user: User) -> Session:
    return Session(id=uuid.uuid4(), user_id=user.id, repo_id=uuid.uuid4(), status="running")


async def test_authorize_stream_succeeds_for_the_owning_approved_user():
    user = _user(approved=True)
    session = _session_for(user)
    request, fake_db = _fake_request(
        session={"user_id": str(user.id)},
        rows={(User, user.id): user, (Session, session.id): session},
    )

    await _authorize_stream(request, session.id)

    assert fake_db.committed is True


async def test_authorize_stream_401s_when_no_user_id_cookie():
    request, _ = _fake_request(session={}, rows={})

    with pytest.raises(HTTPException) as exc_info:
        await _authorize_stream(request, uuid.uuid4())

    assert exc_info.value.status_code == 401


async def test_authorize_stream_401s_when_cookie_points_at_a_deleted_user():
    request, _ = _fake_request(session={"user_id": str(uuid.uuid4())}, rows={})

    with pytest.raises(HTTPException) as exc_info:
        await _authorize_stream(request, uuid.uuid4())

    assert exc_info.value.status_code == 401


async def test_authorize_stream_403s_for_an_unapproved_user():
    user = _user(approved=False)
    request, _ = _fake_request(session={"user_id": str(user.id)}, rows={(User, user.id): user})

    with pytest.raises(HTTPException) as exc_info:
        await _authorize_stream(request, uuid.uuid4())

    assert exc_info.value.status_code == 403


async def test_authorize_stream_denies_a_session_owned_by_someone_else():
    user = _user(approved=True)
    other_user = _user(approved=True)
    someone_elses_session = _session_for(other_user)
    request, _ = _fake_request(
        session={"user_id": str(user.id)},
        rows={(User, user.id): user, (Session, someone_elses_session.id): someone_elses_session},
    )

    with pytest.raises(PermissionDenied):
        await _authorize_stream(request, someone_elses_session.id)


async def test_authorize_stream_denies_a_nonexistent_session():
    user = _user(approved=True)
    request, _ = _fake_request(session={"user_id": str(user.id)}, rows={(User, user.id): user})

    with pytest.raises(PermissionDenied):
        await _authorize_stream(request, uuid.uuid4())


async def test_stream_events_never_subscribes_when_authorization_fails():
    """The whole point of moving the check inline: it must fully resolve (and
    its DB session close) *before* any subscription is opened -- proven here
    by a broker that fails the test if `attach` is called at all.

    This matters more under the multiplexed broker than it did before: an
    attach that slipped through on a rejected request would leak a subscriber
    into a map shared by every stream on the process, not just waste one
    short-lived connection."""

    class _ExplodingBroker:
        async def attach(self, session_id):
            raise AssertionError("SessionBroker.attach must not be called when authorization fails")

    request, _ = _fake_request(session={}, rows={})

    with pytest.raises(HTTPException):
        await stream_events(uuid.uuid4(), request, broker=_ExplodingBroker())


class _FakePubSub:
    """Scripted `get_message` responses -- `None` simulates a keepalive
    timeout, a dict simulates a real published message. Raises if asked for
    more than scripted, same convention as tests/fakes.py's FakeLLMPort in
    agent_loop."""

    def __init__(self, responses: list) -> None:
        self._responses = list(responses)
        self.subscribed_to: str | None = None
        self.unsubscribed_from: str | None = None

    async def subscribe(self, channel: str) -> None:
        self.subscribed_to = channel

    async def get_message(self, ignore_subscribe_messages: bool = False, timeout: float = 0.0):
        if not self._responses:
            raise AssertionError("FakePubSub ran out of scripted responses")
        return self._responses.pop(0)

    async def unsubscribe(self, channel: str) -> None:
        self.unsubscribed_from = channel


class _FakeRedis:
    def __init__(self, pubsub: _FakePubSub) -> None:
        self._pubsub = pubsub

    def pubsub(self) -> _FakePubSub:
        return self._pubsub


async def test_subscribe_yields_keepalive_on_timeout_then_resumes_on_a_real_message():
    pubsub = _FakePubSub([None, {"type": "message", "data": b'{"type":"status"}'}])
    bus = EventBus(_FakeRedis(pubsub))

    stream = bus.subscribe(uuid.uuid4())
    first = await stream.__anext__()
    second = await stream.__anext__()

    assert first == ": keepalive\n\n"
    assert second == 'data: {"type":"status"}\n\n'
    await stream.aclose()
    assert pubsub.unsubscribed_from == pubsub.subscribed_to


async def test_subscribe_survives_multiple_consecutive_timeouts():
    """Regression test for the broken first attempt (asyncio.wait_for around
    pubsub.listen()) -- a real session going quiet for several keepalive
    intervals in a row must not kill the stream."""
    pubsub = _FakePubSub([None, None, None, {"type": "message", "data": "hi"}])
    bus = EventBus(_FakeRedis(pubsub))

    stream = bus.subscribe(uuid.uuid4())
    results = [await stream.__anext__() for _ in range(4)]

    assert results == [": keepalive\n\n", ": keepalive\n\n", ": keepalive\n\n", "data: hi\n\n"]
    await stream.aclose()
