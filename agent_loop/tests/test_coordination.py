"""
The claim / lease / fencing protocol against real Postgres
(claude/NewArchitecture.md §5).

These are deliberately not unit tests with a fake database. Every property
worth asserting here *is* a Postgres semantic -- `FOR UPDATE SKIP LOCKED`
handing two concurrent claimers different rows, `now()` moving past
`lease_until` without anything firing, a fenced UPDATE matching zero rows. A
fake would only test that we can write Python.
"""

import asyncio
import itertools
import random
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from cloudagent_core.db.models import GithubInstallation, Repo, Session, User
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.exceptions import SessionFenced
from app.repositories.coordination_repository import CoordinationRepository
from app.repositories.event_repository import EventRepository

_LEASE = 60
_ids = itertools.count(1)


async def _make_session(db: AsyncSession, *, status: str = "runnable", n: int | None = None, **kwargs) -> Session:
    """One full FK chain per session -- `sessions` needs a repo, which needs a
    GithubInstallation, which needs a User.

    `n` seeds every unique GitHub id in the chain. It defaults to a per-process
    counter, which is fine for the savepoint-rolled-back tests; the one test
    that commits for real passes its own random value, because a counter that
    restarts at 1 each pytest run collides with anything a previous run left
    behind.
    """
    n = next(_ids) if n is None else n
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
    session_row = Session(user=user, repo=repo, status=status, base_branch="main", **kwargs)
    db.add_all([user, installation, repo, session_row])
    await db.commit()
    return session_row


@pytest_asyncio.fixture
async def coord(db_session: AsyncSession) -> CoordinationRepository:
    return CoordinationRepository(db_session)


@pytest_asyncio.fixture
async def events(db_session: AsyncSession) -> EventRepository:
    return EventRepository(db_session)


# --------------------------------------------------------------------------
# Worker registration and epochs
# --------------------------------------------------------------------------


async def test_register_worker_bumps_epoch_on_restart(coord: CoordinationRepository):
    first = await coord.register_worker("machine-a")
    second = await coord.register_worker("machine-a")
    third = await coord.register_worker("machine-a")
    assert (first, second, third) == (1, 2, 3)


async def test_heartbeat_fails_once_epoch_is_superseded(coord: CoordinationRepository):
    """The zombie-detection mechanism: a surviving old incarnation finds out it
    is stale from the heartbeat it was running anyway."""
    epoch = await coord.register_worker("machine-a")
    assert await coord.heartbeat_worker("machine-a", epoch) is True

    await coord.register_worker("machine-a")  # a restart bumps it out from under us
    assert await coord.heartbeat_worker("machine-a", epoch) is False


# --------------------------------------------------------------------------
# Claiming
# --------------------------------------------------------------------------


async def test_claim_takes_a_runnable_session(coord: CoordinationRepository, db_session: AsyncSession):
    session_row = await _make_session(db_session, status="runnable")
    epoch = await coord.register_worker("machine-a")

    claimed = await coord.claim("machine-a", epoch, _LEASE)

    assert claimed is not None
    assert claimed.session_id == session_row.id
    assert claimed.is_takeover is False

    await db_session.refresh(session_row)
    assert session_row.status == "running"
    assert session_row.owner_id == "machine-a"
    assert session_row.owner_epoch == epoch
    assert session_row.lease_until is not None


async def test_claim_returns_none_when_nothing_is_runnable(coord: CoordinationRepository, db_session: AsyncSession):
    await _make_session(db_session, status="idle")
    epoch = await coord.register_worker("machine-a")
    assert await coord.claim("machine-a", epoch, _LEASE) is None


async def test_claim_ignores_blocked_sessions(coord: CoordinationRepository, db_session: AsyncSession):
    """A session waiting on a human has no work to claim -- picking it up would
    start a turn with nothing to respond to."""
    await _make_session(db_session, status="blocked")
    epoch = await coord.register_worker("machine-a")
    assert await coord.claim("machine-a", epoch, _LEASE) is None


async def test_claim_does_not_steal_a_live_lease(coord: CoordinationRepository, db_session: AsyncSession):
    await _make_session(
        db_session,
        status="running",
        owner_id="machine-a",
        owner_epoch=1,
        lease_until=datetime.now(timezone.utc) + timedelta(seconds=_LEASE),
    )
    epoch = await coord.register_worker("machine-b")
    assert await coord.claim("machine-b", epoch, _LEASE) is None


async def test_claim_recovers_a_session_whose_owner_died(coord: CoordinationRepository, db_session: AsyncSession):
    """The property that deletes CrashRecoverySweep entirely: an expired lease
    needs no detection step. Nothing fires when `lease_until` passes -- the
    ordinary claim query simply starts matching the row."""
    session_row = await _make_session(
        db_session,
        status="running",
        owner_id="machine-a",
        owner_epoch=1,
        lease_until=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    epoch = await coord.register_worker("machine-b")

    claimed = await coord.claim("machine-b", epoch, _LEASE)

    assert claimed is not None
    assert claimed.session_id == session_row.id
    assert claimed.is_takeover is True
    assert claimed.previous_owner == "machine-a"

    await db_session.refresh(session_row)
    assert session_row.owner_id == "machine-b"
    # Poison detection (§7.4): a command that kills its sandbox every time
    # shows up as this counter climbing.
    assert session_row.crash_count == 1


async def test_claim_is_fifo_by_updated_at(coord: CoordinationRepository, db_session: AsyncSession):
    older = await _make_session(db_session, status="runnable")
    newer = await _make_session(db_session, status="runnable")
    await db_session.execute(
        text("UPDATE sessions SET updated_at = now() - interval '1 hour' WHERE id = :id"), {"id": older.id}
    )
    await db_session.commit()

    epoch = await coord.register_worker("machine-a")
    first = await coord.claim("machine-a", epoch, _LEASE)
    second = await coord.claim("machine-a", epoch, _LEASE)

    assert first is not None and second is not None
    assert (first.session_id, second.session_id) == (older.id, newer.id)


# --------------------------------------------------------------------------
# Leases
# --------------------------------------------------------------------------


async def test_renew_leases_extends_every_owned_session_in_one_statement(
    coord: CoordinationRepository, db_session: AsyncSession
):
    """The O(workers)-not-O(sessions) property, asserted directly: one call
    renews all three."""
    epoch = await coord.register_worker("machine-a")
    for _ in range(3):
        await _make_session(db_session, status="runnable")
        await coord.claim("machine-a", epoch, _LEASE)
    await _make_session(db_session, status="runnable")  # unclaimed, must not be touched

    renewed = await coord.renew_leases("machine-a", epoch, _LEASE)
    assert renewed == 3


async def test_a_zombie_can_still_renew_its_own_leases_hence_the_statement_order(
    coord: CoordinationRepository, db_session: AsyncSession
):
    """Encodes *why* `heartbeat_worker` must be checked before `renew_leases`.

    Bumping the `workers` epoch does not rewrite session rows -- they still
    carry `owner_epoch = <old>`. So a superseded incarnation's *lease* renewal
    still matches, and would keep a dead worker's sessions alive indefinitely
    if it ran unguarded. What stops it is the `workers` heartbeat matching zero
    rows first (asserted in `test_heartbeat_fails_once_epoch_is_superseded`),
    which is the signal to halt before ever reaching this statement.

    Epoch makes the zombie *notice*; only another worker claiming the session
    makes it harmless.
    """
    epoch = await coord.register_worker("machine-a")
    await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)

    await coord.register_worker("machine-a")  # restart bumps the workers row only

    assert await coord.heartbeat_worker("machine-a", epoch) is False, "the halt signal must fire"
    assert await coord.renew_leases("machine-a", epoch, _LEASE) == 1, (
        "and this is what it protects against -- the stale incarnation can still reach its own leases"
    )


async def test_release_predecessor_sessions_frees_them_immediately(
    coord: CoordinationRepository, db_session: AsyncSession
):
    """Without this step, a restarted worker's old sessions sit unclaimable
    until their lease expires -- bumping the epoch alone does not free them."""
    old_epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", old_epoch, _LEASE)

    new_epoch = await coord.register_worker("machine-a")
    freed = await coord.release_predecessor_sessions("machine-a", new_epoch)

    assert freed == 1
    await db_session.refresh(session_row)
    assert session_row.status == "runnable"
    assert session_row.owner_id is None
    assert session_row.lease_until is None


async def test_release_returns_session_to_a_resting_state(coord: CoordinationRepository, db_session: AsyncSession):
    epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)

    assert await coord.release(session_row.id, "machine-a", epoch, "blocked") is True

    await db_session.refresh(session_row)
    assert session_row.status == "blocked"
    assert session_row.owner_id is None


async def test_release_is_fenced(coord: CoordinationRepository, db_session: AsyncSession):
    """A worker that lost the session must not stomp the new owner's status."""
    epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)

    assert await coord.release(session_row.id, "machine-a", epoch + 99, "idle") is False


async def test_live_workers_excludes_stale_ones(coord: CoordinationRepository, db_session: AsyncSession):
    await coord.register_worker("machine-a")
    await coord.register_worker("machine-b")
    await db_session.execute(
        text("UPDATE workers SET last_heartbeat = now() - interval '5 minutes' WHERE id = 'machine-b'")
    )
    await db_session.commit()

    assert await coord.live_workers(stale_after_seconds=30) == ["machine-a"]


# --------------------------------------------------------------------------
# Fencing -- the point of the whole exercise
# --------------------------------------------------------------------------


async def test_append_allocates_monotonic_seq(
    coord: CoordinationRepository, events: EventRepository, db_session: AsyncSession
):
    epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)

    seqs = [
        await events.append(
            session_id=session_row.id,
            worker_id="machine-a",
            epoch=epoch,
            type="assistant_msg",
            payload=[{"type": "text", "text": f"m{i}"}],
        )
        for i in range(3)
    ]

    assert seqs == [1, 2, 3]
    await db_session.refresh(session_row)
    assert session_row.seq == 3  # the counter and the rows it names cannot drift


async def test_append_is_rejected_once_another_worker_takes_over(
    coord: CoordinationRepository, events: EventRepository, db_session: AsyncSession
):
    """The duplicate-loop failure mode, prevented.

    machine-a claims a session and starts working. Its lease expires (a GC
    pause, a partition). machine-b takes over. machine-a wakes up and tries to
    keep writing -- and Postgres refuses, because it is in the write path in a
    way Redis never could be.
    """
    epoch_a = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch_a, _LEASE)

    await events.append(
        session_id=session_row.id,
        worker_id="machine-a",
        epoch=epoch_a,
        type="assistant_msg",
        payload=[{"type": "text", "text": "before the pause"}],
    )

    # machine-a stalls; the lease lapses and machine-b legitimately takes over.
    await db_session.execute(
        text("UPDATE sessions SET lease_until = now() - interval '1 second' WHERE id = :id"), {"id": session_row.id}
    )
    await db_session.commit()
    epoch_b = await coord.register_worker("machine-b")
    assert await coord.claim("machine-b", epoch_b, _LEASE) is not None

    with pytest.raises(SessionFenced):
        await events.append(
            session_id=session_row.id,
            worker_id="machine-a",
            epoch=epoch_a,
            type="assistant_msg",
            payload=[{"type": "text", "text": "written by a worker that no longer owns this"}],
        )

    # And the rejected write left no trace, including on the counter.
    await db_session.refresh(session_row)
    assert session_row.seq == 1


async def test_append_is_rejected_for_a_stale_epoch_of_the_same_worker(
    coord: CoordinationRepository, events: EventRepository, db_session: AsyncSession
):
    """Same machine id, previous incarnation -- the case a plain owner check
    would miss and only the epoch catches."""
    epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)

    with pytest.raises(SessionFenced):
        await events.append(
            session_id=session_row.id,
            worker_id="machine-a",
            epoch=epoch - 1,
            type="assistant_msg",
            payload=[{"type": "text", "text": "from the zombie"}],
        )


# --------------------------------------------------------------------------
# Reading the log back
# --------------------------------------------------------------------------


async def test_load_history_projects_events_without_synthesis(
    coord: CoordinationRepository, events: EventRepository, db_session: AsyncSession
):
    """Contrast with `MessageRepository.load_history`, which has to fabricate
    every tool_result back into place from a separate table. Here each row
    already is one history message."""
    epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)
    append = lambda **kw: events.append(session_id=session_row.id, worker_id="machine-a", epoch=epoch, **kw)  # noqa: E731

    await append(type="user_msg", payload=[{"type": "text", "text": "fix the tests"}])
    await append(
        type="assistant_msg",
        payload=[
            {"type": "text", "text": "checking"},
            {"type": "tool_use", "id": "tu_1", "name": "shell_exec", "input": {"command": "pytest"}},
        ],
    )
    await append(
        type="tool_result",
        payload=[{"type": "tool_result", "tool_use_id": "tu_1", "content": "ok", "is_error": False}],
        tool_name="shell_exec",
    )

    history = await events.load_history(session_row.id)

    assert [m["role"] for m in history] == ["user", "assistant", "user"]
    assert history[1]["content"][1]["id"] == "tu_1"
    assert history[2]["content"][0]["tool_use_id"] == "tu_1"


async def test_unmatched_tool_use_ids_finds_calls_that_were_in_flight(
    coord: CoordinationRepository, events: EventRepository, db_session: AsyncSession
):
    """Replaces the `pending` tool_calls row: "what was running when we died"
    is derived from the log rather than stored."""
    epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)
    append = lambda **kw: events.append(session_id=session_row.id, worker_id="machine-a", epoch=epoch, **kw)  # noqa: E731

    await append(
        type="assistant_msg",
        payload=[
            {"type": "tool_use", "id": "tu_done", "name": "shell_exec", "input": {}},
            {"type": "tool_use", "id": "tu_inflight", "name": "shell_exec", "input": {}},
        ],
    )
    await append(
        type="tool_result",
        payload=[{"type": "tool_result", "tool_use_id": "tu_done", "content": "ok", "is_error": False}],
    )

    assert await events.unmatched_tool_use_ids(session_row.id) == ["tu_inflight"]


async def test_tool_output_is_stored_beside_the_event_not_inside_it(
    coord: CoordinationRepository, events: EventRepository, db_session: AsyncSession
):
    epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)

    seq = await events.append(
        session_id=session_row.id,
        worker_id="machine-a",
        epoch=epoch,
        type="tool_result",
        payload=[{"type": "tool_result", "tool_use_id": "tu_1", "content": "truncated...", "is_error": False}],
        tool_name="shell_exec",
    )
    await events.save_tool_output(session_id=session_row.id, seq=seq, content="x" * 100_000)
    await db_session.commit()

    stored = await db_session.execute(
        text("SELECT length(content) AS n FROM tool_outputs WHERE session_id = :s AND seq = :q"),
        {"s": session_row.id, "q": seq},
    )
    assert stored.scalar_one() == 100_000


# --------------------------------------------------------------------------
# Real concurrency -- needs its own connections, so it manages its own data
# --------------------------------------------------------------------------


async def test_concurrent_claims_never_hand_two_workers_the_same_session(migrated_test_db):
    """`FOR UPDATE SKIP LOCKED` is the entire mutual-exclusion story, so it is
    worth proving across genuinely separate connections rather than trusting
    it. The savepoint fixture cannot express this -- two claimers must see each
    other's committed rows -- so this test owns its own engine and data, using
    random ids and deleting in FK order so it stays re-runnable.
    """
    engine = create_async_engine(migrated_test_db)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    marker = uuid.uuid4().hex[:8]
    base = random.randrange(10_000_000, 90_000_000)
    session_ids: list[uuid.UUID] = []
    user_ids: list[uuid.UUID] = []

    try:
        async with factory() as db:
            for offset in range(4):
                row = await _make_session(db, status="runnable", n=base + offset)
                session_ids.append(row.id)
                user_ids.append(row.user_id)

        async def claim_two(worker: str) -> list[uuid.UUID]:
            async with factory() as db:
                coord = CoordinationRepository(db)
                worker_id = f"{worker}-{marker}"
                epoch = await coord.register_worker(worker_id)
                await db.commit()
                got = []
                for _ in range(2):
                    claimed = await coord.claim(worker_id, epoch, _LEASE)
                    await db.commit()
                    if claimed is not None and claimed.session_id in session_ids:
                        got.append(claimed.session_id)
                return got

        a, b = await asyncio.gather(claim_two("worker-a"), claim_two("worker-b"))

        overlap = set(a) & set(b)
        assert not overlap, f"the same session was claimed twice: {overlap}"
        assert len(a) + len(b) == 4, "every queued session should have been picked up exactly once"

    finally:
        async with factory() as db:
            for statement, params in (
                ("DELETE FROM events WHERE session_id = ANY(:ids)", {"ids": session_ids}),
                ("DELETE FROM tool_outputs WHERE session_id = ANY(:ids)", {"ids": session_ids}),
                ("DELETE FROM sessions WHERE id = ANY(:ids)", {"ids": session_ids}),
                ("DELETE FROM repos WHERE installation_id IN "
                 "(SELECT id FROM github_installations WHERE user_id = ANY(:ids))", {"ids": user_ids}),
                ("DELETE FROM github_installations WHERE user_id = ANY(:ids)", {"ids": user_ids}),
                ("DELETE FROM users WHERE id = ANY(:ids)", {"ids": user_ids}),
                ("DELETE FROM workers WHERE id LIKE :pattern", {"pattern": f"%-{marker}"}),
            ):
                await db.execute(text(statement), params)
            await db.commit()
        await engine.dispose()


# --------------------------------------------------------------------------
# Crash recovery inputs (§7.4)
# --------------------------------------------------------------------------


async def test_recovery_can_identify_and_then_close_an_interrupted_tool_call(
    coord: CoordinationRepository, events: EventRepository, db_session: AsyncSession
):
    """End to end for the takeover path: a call left unanswered by a dead
    worker is found, closed with an explicit unknown-outcome result, and then
    no longer reported -- which is what makes the rebuilt history valid for the
    next LLM call rather than a `tool_use` with nothing answering it."""
    epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)
    append = lambda **kw: events.append(session_id=session_row.id, worker_id="machine-a", epoch=epoch, **kw)  # noqa: E731

    await append(
        type="assistant_msg",
        payload=[{"type": "tool_use", "id": "tu_interrupted", "name": "shell_exec", "input": {}}],
    )
    assert await events.unmatched_tool_use_ids(session_row.id) == ["tu_interrupted"]

    await append(
        type="tool_result",
        payload=[
            {
                "type": "tool_result",
                "tool_use_id": "tu_interrupted",
                "content": "execution was interrupted and its outcome is unknown",
                "is_error": True,
            }
        ],
    )

    assert await events.unmatched_tool_use_ids(session_row.id) == []
    history = await events.load_history(session_row.id)
    assert [b["type"] for m in history for b in m["content"]] == ["tool_use", "tool_result"]


# --------------------------------------------------------------------------
# Git checkpoints (§7.2)
# --------------------------------------------------------------------------


async def test_checkpoint_records_the_last_pushed_commit(coord: CoordinationRepository, db_session: AsyncSession):
    """`head_commit` is the boundary between work that survived a crash and
    work the sandbox uniquely owned -- a rebuilt sandbox clones at this SHA."""
    epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)

    assert await coord.record_base_commit(session_row.id, "machine-a", epoch, base_commit="base111") is True
    assert await coord.record_checkpoint(session_row.id, "machine-a", epoch, head_commit="head222") is True

    await db_session.refresh(session_row)
    assert (session_row.base_commit, session_row.head_commit) == ("base111", "head222")


async def test_checkpoint_writes_are_fenced_like_every_other_write(
    coord: CoordinationRepository, db_session: AsyncSession
):
    """A worker that lost the session must not rewrite the recovery point --
    that would send the real owner's next rebuild to the wrong commit."""
    epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)
    await coord.record_checkpoint(session_row.id, "machine-a", epoch, head_commit="good")

    assert await coord.record_checkpoint(session_row.id, "machine-a", epoch + 99, head_commit="stale") is False

    await db_session.refresh(session_row)
    assert session_row.head_commit == "good"


async def test_base_commit_is_the_never_started_signal(coord: CoordinationRepository, db_session: AsyncSession):
    """`SessionWorker._is_first_run` reads exactly this to decide whether to
    *create* the working branch or *check it out*.

    Regression test for a real bug: once every session began arriving the same
    way -- claimed off the queue with its first message already in the log --
    the worker lost the `initial_message is not None` signal it had used to
    tell new from resumed, and every brand-new session tried to `git checkout`
    a branch that did not exist yet. `base_commit` is written exactly once, by
    `_create_working_branch`, so its absence is a precise substitute. Anything
    that starts writing it earlier breaks new-session startup.
    """
    epoch = await coord.register_worker("machine-a")
    session_row = await _make_session(db_session, status="runnable")
    await coord.claim("machine-a", epoch, _LEASE)

    await db_session.refresh(session_row)
    assert session_row.base_commit is None, "a session that has never run has no base commit"

    await coord.record_base_commit(session_row.id, "machine-a", epoch, base_commit="abc123")

    await db_session.refresh(session_row)
    assert session_row.base_commit == "abc123", "and once its branch exists, it does"
