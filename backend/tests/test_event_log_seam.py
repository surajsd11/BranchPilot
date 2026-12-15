"""
The seam between backend and agent_loop (claude/NewArchitecture.md §5.1, §6.2).

These two services now communicate through nothing but shared rows: backend
appends a `user_msg` and flips the session to `runnable`; a worker claims it,
appends its own events, and releases. There is no RPC left to mock, so the
contract *is* the table -- which makes this the one place a bug in either
direction would otherwise go unnoticed, since each service's own tests only
ever exercise its own half.

The worker's side is written here as the same SQL
`agent_loop`'s `EventRepository.append` / `CoordinationRepository.claim` issue
(cross-package imports are impossible -- both packages are named `app`, and
`test.sh` runs them as separate pytest processes for exactly that reason).
Those code paths have direct coverage in `agent_loop/tests/test_coordination.py`;
what is under test *here* is backend's real code on both ends of them.
"""

import itertools
import uuid

import pytest
from cloudagent_core.db.models import GithubInstallation, Repo, Session, User
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.event_repository import ACCEPTS_MESSAGES, EventRepository

_ids = itertools.count(900_000)


async def _make_session(db: AsyncSession, *, status: str = "idle") -> Session:
    n = next(_ids)
    user = User(github_user_id=n, github_login=f"user{n}")
    installation = GithubInstallation(user=user, installation_id=n, account_login=f"user{n}", account_type="User")
    repo = Repo(
        installation=installation,
        github_repo_id=n,
        owner=f"user{n}",
        name=f"repo{n}",
        default_branch="main",
        private=False,
    )
    row = Session(user=user, repo=repo, status=status, base_branch="main")
    db.add_all([user, installation, repo, row])
    await db.commit()
    return row


async def _worker_claims(db: AsyncSession, session_id: uuid.UUID, worker_id: str, epoch: int) -> None:
    await db.execute(
        text(
            """
            INSERT INTO workers (id, epoch, last_heartbeat) VALUES (:w, :e, now())
            ON CONFLICT (id) DO UPDATE SET epoch = :e, last_heartbeat = now()
            """
        ),
        {"w": worker_id, "e": epoch},
    )
    await db.execute(
        text(
            """
            UPDATE sessions SET status='running', owner_id=:w, owner_epoch=:e,
                   lease_until = now() + interval '30 seconds'
             WHERE id = :id AND (status='runnable' OR (status='running' AND lease_until < now()))
            """
        ),
        {"w": worker_id, "e": epoch, "id": session_id},
    )
    await db.commit()


async def _worker_appends(db: AsyncSession, session_id, worker_id, epoch, type_, payload, tool_name=None) -> int | None:
    result = await db.execute(
        text(
            """
            WITH bump AS (
                UPDATE sessions SET seq = seq + 1, updated_at = now()
                 WHERE id = :id AND owner_id = :w AND owner_epoch = :e
                RETURNING seq
            )
            INSERT INTO events (session_id, seq, type, payload, tool_name)
            SELECT :id, bump.seq, :t, CAST(:p AS jsonb), :tn FROM bump
            RETURNING seq
            """
        ),
        {"id": session_id, "w": worker_id, "e": epoch, "t": type_, "p": __import__("json").dumps(payload), "tn": tool_name},
    )
    seq = result.scalar_one_or_none()
    await db.commit()
    return seq


async def test_a_full_turn_round_trips_from_backend_through_a_worker_and_back(db_session: AsyncSession):
    """The whole loop, with no RPC anywhere in it."""
    events = EventRepository(db_session)
    session_row = await _make_session(db_session, status="idle")

    # 1. Backend accepts a message: two writes, no worker lookup.
    seq = await events.append_user_message(session_row.id, "fix the failing test")
    await db_session.commit()
    assert seq == 1
    await db_session.refresh(session_row)
    assert session_row.status == "runnable", "the append must also queue the session"

    # 2. Some worker claims it. Which one is nobody's business.
    await _worker_claims(db_session, session_row.id, "machine-a", 1)

    # 3. The worker works: an assistant turn with a tool call, then its result.
    await _worker_appends(
        db_session, session_row.id, "machine-a", 1, "assistant_msg",
        [
            {"type": "text", "text": "Running the tests."},
            {"type": "tool_use", "id": "tu_1", "name": "shell_exec", "input": {"command": "pytest"}},
        ],
    )
    await _worker_appends(
        db_session, session_row.id, "machine-a", 1, "tool_result",
        [{"type": "tool_result", "tool_use_id": "tu_1", "content": "1 failed", "is_error": True}],
        tool_name="shell_exec",
    )

    # 4. Backend renders history -- tool results folded into the tool card that
    #    asked for them, never shown as their own chat bubble.
    messages = await events.list_messages(session_row.id)

    assert [m.role for m in messages] == ["user", "assistant"]
    assert messages[0].content == [{"type": "text", "text": "fix the failing test"}]

    assistant = messages[1]
    assert len(assistant.tool_calls) == 1
    call = assistant.tool_calls[0]
    assert (call.tool_use_id, call.tool_name, call.status) == ("tu_1", "shell_exec", "error")
    assert call.output == {"content": "1 failed"}
    assert call.input == {"command": "pytest"}


async def test_backfill_returns_exactly_what_a_reconnecting_browser_missed(db_session: AsyncSession):
    events = EventRepository(db_session)
    session_row = await _make_session(db_session, status="idle")
    await events.append_user_message(session_row.id, "go")
    await db_session.commit()
    await _worker_claims(db_session, session_row.id, "machine-a", 1)
    for i in range(4):
        await _worker_appends(
            db_session, session_row.id, "machine-a", 1, "assistant_msg", [{"type": "text", "text": f"m{i}"}]
        )

    missed = await events.events_after(session_row.id, after_seq=3)

    assert [e.seq for e in missed] == [4, 5], "only events after the browser's Last-Event-ID"
    assert await events.latest_seq(session_row.id) == 5


async def test_a_message_is_refused_while_a_worker_is_mid_turn(db_session: AsyncSession):
    """The guard that makes 'no mid-turn interjection' honest rather than a
    silently swallowed message."""
    events = EventRepository(db_session)
    session_row = await _make_session(db_session, status="idle")
    await events.append_user_message(session_row.id, "first")
    await db_session.commit()
    await _worker_claims(db_session, session_row.id, "machine-a", 1)

    assert await events.append_user_message(session_row.id, "actually, stop") is None

    await db_session.refresh(session_row)
    assert session_row.status == "running", "a refused append must not disturb the session"
    assert session_row.seq == 1


@pytest.mark.parametrize("status", ["idle", "blocked", "failed", "runnable"])
async def test_every_resting_state_accepts_a_message(db_session: AsyncSession, status: str):
    events = EventRepository(db_session)
    session_row = await _make_session(db_session, status=status)
    assert await events.append_user_message(session_row.id, "hello") is not None


async def test_a_users_reply_makes_a_blocked_session_claimable_again(db_session: AsyncSession):
    """§5.5's round trip: the worker released the session rather than waiting,
    so the reply is what wakes it -- and any worker can pick it up, not the one
    that asked the question."""
    events = EventRepository(db_session)
    session_row = await _make_session(db_session, status="runnable")
    await events.append_user_message(session_row.id, "start")
    await db_session.commit()
    await _worker_claims(db_session, session_row.id, "machine-a", 1)

    # The worker blocks on a question and releases.
    await db_session.execute(
        text(
            "UPDATE sessions SET status='blocked', owner_id=NULL, owner_epoch=NULL, lease_until=NULL "
            "WHERE id = :id"
        ),
        {"id": session_row.id},
    )
    await db_session.commit()

    assert await events.append_user_message(session_row.id, "use postgres") is not None

    await db_session.refresh(session_row)
    assert session_row.status == "runnable"

    # A *different* machine picks it up.
    await _worker_claims(db_session, session_row.id, "machine-b", 1)
    await db_session.refresh(session_row)
    assert session_row.owner_id == "machine-b"


async def test_an_append_from_a_fenced_worker_is_rejected_at_the_seam(db_session: AsyncSession):
    """Same guarantee `agent_loop`'s tests assert from the other side, checked
    here against backend's view of the row: the stale worker's write leaves no
    trace, including on the counter backend reads."""
    events = EventRepository(db_session)
    session_row = await _make_session(db_session, status="idle")
    await events.append_user_message(session_row.id, "go")
    await db_session.commit()
    await _worker_claims(db_session, session_row.id, "machine-a", 1)
    await _worker_appends(
        db_session, session_row.id, "machine-a", 1, "assistant_msg", [{"type": "text", "text": "mine"}]
    )

    # machine-a stalls long enough for its lease to lapse -- the only way
    # machine-b can legitimately take over. (`_worker_claims` mirrors the real
    # claim predicate, so without this it correctly refuses to steal a live
    # lease and the takeover silently would not happen.)
    await db_session.execute(
        text("UPDATE sessions SET lease_until = now() - interval '1 second' WHERE id = :id"),
        {"id": session_row.id},
    )
    await db_session.commit()
    await _worker_claims(db_session, session_row.id, "machine-b", 1)
    rejected = await _worker_appends(
        db_session, session_row.id, "machine-a", 1, "assistant_msg", [{"type": "text", "text": "stale"}]
    )

    assert rejected is None
    messages = await events.list_messages(session_row.id)
    assert [m.content[0].get("text") for m in messages] == ["go", "mine"]


async def test_a_session_in_its_creation_default_status_accepts_its_first_message(
    db_session: AsyncSession,
):
    """Regression test for a bug that reached a running system.

    `ACCEPTS_MESSAGES` listed the resting states a *returning* user can write
    to and omitted the status a brand-new row is created in. So the very first
    message of every new session matched zero rows and was dropped -- silently,
    because `create_session` ignored the returned seq. The session sat in its
    initial state forever with an empty log, no worker ever claimed it, and the
    SSE stream emitted keepalives and nothing else.

    Deliberately built from the model default rather than a literal status, so
    that changing `Session.status`'s default cannot reintroduce this without
    failing here.
    """
    n = next(_ids)
    user = User(github_user_id=n, github_login=f"user{n}")
    installation = GithubInstallation(user=user, installation_id=n, account_login=f"user{n}", account_type="User")
    repo = Repo(
        installation=installation,
        github_repo_id=n,
        owner=f"user{n}",
        name=f"repo{n}",
        default_branch="main",
        private=False,
    )
    fresh = Session(user=user, repo=repo, base_branch="main")  # no explicit status
    db_session.add_all([user, installation, repo, fresh])
    await db_session.commit()

    assert fresh.status in ACCEPTS_MESSAGES, (
        f"a newly created session is {fresh.status!r}, which ACCEPTS_MESSAGES does not include -- "
        "its first message would be silently dropped"
    )

    seq = await EventRepository(db_session).append_user_message(fresh.id, "first message")
    assert seq == 1

    await db_session.refresh(fresh)
    assert fresh.status == "runnable", "and the session must actually become claimable"


def test_accepts_messages_covers_every_resting_state():
    """`running` is the only status a user may not write to.

    This constant and the SQL that actually gates the write used to be two
    separate lists, and they drifted: `done` was in neither, which made a
    cleanly-finished session un-resumable. The SQL is now built from this
    tuple, so the remaining risk is this tuple being wrong -- which is what
    this test pins down.
    """
    from app.repositories.event_repository import _ACCEPTED_STATUS_SQL, ACCEPTS_MESSAGES

    assert "done" in ACCEPTS_MESSAGES, "a cleanly finished session must still accept a follow-up message"
    assert "running" not in ACCEPTS_MESSAGES, "mid-turn interjection is deliberately unsupported"
    # The gate the database actually applies is derived from the tuple above.
    for status in ACCEPTS_MESSAGES:
        assert f"'{status}'" in _ACCEPTED_STATUS_SQL
