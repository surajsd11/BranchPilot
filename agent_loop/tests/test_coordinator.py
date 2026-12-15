"""
The process-level coordinator: backoff policy, claim loop, heartbeat halt
(claude/NewArchitecture.md §5.2.1, §5.3).

`PollBackoff` is pure and tested directly. The loops are tested against real
Postgres but with tiny intervals, driven for a beat and then cancelled -- the
behaviour worth asserting is *what they do to the database*, not their timing.
"""

import asyncio
import itertools

import pytest
import pytest_asyncio
from cloudagent_core.db.models import GithubInstallation, Repo, Session, User
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.loop.coordinator import PollBackoff, WorkerCoordinator
from app.repositories.coordination_repository import ClaimedSession, CoordinationRepository

_ids = itertools.count(500_000)


async def _make_session(db: AsyncSession, *, status: str = "runnable") -> Session:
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
    session_row = Session(user=user, repo=repo, status=status, base_branch="main")
    db.add_all([user, installation, repo, session_row])
    await db.commit()
    return session_row


async def _drive(coro, seconds: float = 0.3) -> None:
    """Run a never-ending loop for a beat, then cancel it."""
    task = asyncio.create_task(coro)
    await asyncio.sleep(seconds)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


@pytest_asyncio.fixture
async def coordinator_factory(db_session_factory):
    """Builds coordinators sharing the test's single savepoint-scoped
    connection, with intervals small enough to observe inside a test."""

    def build(run_session, **kwargs):
        return WorkerCoordinator(
            db_session_factory,
            run_session,
            worker_id=kwargs.pop("worker_id", "machine-test"),
            lease_seconds=kwargs.pop("lease_seconds", 30),
            heartbeat_interval=kwargs.pop("heartbeat_interval", 0.05),
            poll_minimum=kwargs.pop("poll_minimum", 0.01),
            poll_maximum=kwargs.pop("poll_maximum", 0.05),
            **kwargs,
        )

    return build


# --------------------------------------------------------------------------
# Backoff policy
# --------------------------------------------------------------------------


def test_backoff_pins_at_minimum_while_work_keeps_arriving():
    backoff = PollBackoff(minimum=0.05, maximum=2.0)
    for _ in range(5):
        backoff.on_work_found()
        assert backoff.interval == 0.05


def test_backoff_doubles_when_idle_and_stops_at_the_ceiling():
    backoff = PollBackoff(minimum=0.05, maximum=0.4)
    seen = []
    for _ in range(6):
        backoff.on_idle()
        seen.append(backoff.interval)
    assert seen == [0.1, 0.2, 0.4, 0.4, 0.4, 0.4]


def test_backoff_recovers_immediately_when_work_reappears():
    """The self-correcting property: an idle worker that suddenly gets work
    does not stay slow."""
    backoff = PollBackoff(minimum=0.05, maximum=2.0)
    for _ in range(10):
        backoff.on_idle()
    assert backoff.interval == 2.0
    backoff.on_work_found()
    assert backoff.interval == 0.05


def test_backoff_jitter_stays_within_bounds_and_varies():
    backoff = PollBackoff(minimum=1.0, maximum=1.0, jitter=0.2)
    delays = {round(backoff.next_delay(), 6) for _ in range(50)}
    assert len(delays) > 1, "jitter must actually vary or workers stay synchronised"
    assert all(0.8 <= d <= 1.2 for d in delays)


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------


async def test_register_bumps_epoch_and_frees_predecessor_sessions(
    coordinator_factory, db_session: AsyncSession
):
    coordination = CoordinationRepository(db_session)
    old_epoch = await coordination.register_worker("machine-test")
    session_row = await _make_session(db_session, status="runnable")
    await coordination.claim("machine-test", old_epoch, 30)

    coordinator = coordinator_factory(run_session=None)
    new_epoch = await coordinator.register()

    assert new_epoch == old_epoch + 1
    await db_session.refresh(session_row)
    assert session_row.status == "runnable"
    assert session_row.owner_id is None


# --------------------------------------------------------------------------
# Claim loop
# --------------------------------------------------------------------------


async def test_claim_loop_picks_up_queued_work(coordinator_factory, db_session: AsyncSession):
    session_row = await _make_session(db_session, status="runnable")
    started: list = []

    async def run_session(claimed, worker_id, epoch):
        started.append(claimed.session_id)
        await asyncio.sleep(10)  # hold it, so capacity accounting is observable

    coordinator = coordinator_factory(run_session=run_session)
    await coordinator.register()
    await _drive(coordinator.claim_loop())

    assert started == [session_row.id]


async def test_claim_loop_marks_a_crashed_owners_session_as_a_takeover(
    coordinator_factory, db_session: AsyncSession
):
    await db_session.execute(text("SELECT 1"))
    session_row = await _make_session(db_session, status="runnable")
    coordination = CoordinationRepository(db_session)
    dead_epoch = await coordination.register_worker("machine-dead")
    await coordination.claim("machine-dead", dead_epoch, 30)
    await db_session.execute(
        text("UPDATE sessions SET lease_until = now() - interval '1 second' WHERE id = :id"),
        {"id": session_row.id},
    )
    await db_session.commit()

    takeovers: list = []

    async def run_session(claimed, worker_id, epoch):
        takeovers.append(claimed.is_takeover)
        await asyncio.sleep(10)

    coordinator = coordinator_factory(run_session=run_session)
    await coordinator.register()
    await _drive(coordinator.claim_loop())

    assert takeovers == [True]


async def test_claim_loop_stops_taking_work_at_capacity(coordinator_factory, db_session: AsyncSession):
    """Backpressure -- the thing the old push model could not do. Backend used
    to pick 'least loaded' and push regardless; here a saturated worker simply
    stops polling and rows wait."""
    for _ in range(3):
        await _make_session(db_session, status="runnable")

    async def run_session(claimed, worker_id, epoch):
        await asyncio.sleep(10)

    coordinator = coordinator_factory(run_session=run_session, max_concurrent_sessions=2)
    await coordinator.register()
    await _drive(coordinator.claim_loop())

    assert coordinator.active_session_count == 2
    remaining = await db_session.execute(text("SELECT count(*) FROM sessions WHERE status = 'runnable'"))
    assert remaining.scalar_one() == 1, "the third session should still be queued, not dropped"


async def test_claim_loop_backs_off_when_there_is_nothing_to_do(coordinator_factory, db_session: AsyncSession):
    calls = 0

    async def run_session(claimed, worker_id, epoch):  # pragma: no cover - never reached
        nonlocal calls
        calls += 1

    coordinator = coordinator_factory(run_session=run_session, poll_minimum=0.01, poll_maximum=0.05)
    await coordinator.register()
    await _drive(coordinator.claim_loop(), seconds=0.2)

    assert calls == 0
    assert coordinator._backoff.interval == 0.05, "an idle loop should decay to its ceiling"


# --------------------------------------------------------------------------
# Heartbeat
# --------------------------------------------------------------------------


async def test_heartbeat_renews_every_owned_lease(coordinator_factory, db_session: AsyncSession):
    session_row = await _make_session(db_session, status="runnable")
    coordinator = coordinator_factory(run_session=None)
    epoch = await coordinator.register()
    await CoordinationRepository(db_session).claim("machine-test", epoch, 30)
    await db_session.execute(
        text("UPDATE sessions SET lease_until = now() + interval '1 second' WHERE id = :id"),
        {"id": session_row.id},
    )
    await db_session.commit()

    await _drive(coordinator.heartbeat_loop(), seconds=0.2)

    await db_session.refresh(session_row)
    extended = await db_session.execute(
        text("SELECT lease_until > now() + interval '10 seconds' AS ok FROM sessions WHERE id = :id"),
        {"id": session_row.id},
    )
    assert extended.scalar_one() is True


async def test_heartbeat_halts_the_worker_once_its_epoch_is_superseded(
    coordinator_factory, db_session: AsyncSession
):
    """The zombie stop signal. A superseded worker must abandon everything
    rather than keep writing -- and must *not* try to release its sessions,
    since it can no longer prove it owns them, so the release would itself be
    a fenced write.

    Drives the in-flight session directly rather than through `claim_loop`:
    cancelling that loop mid-statement would poison the savepoint connection
    this test shares with it, and the claim path is already covered above.
    """
    cancelled = asyncio.Event()

    async def never_finishes(claimed, worker_id, epoch):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    session_row = await _make_session(db_session, status="runnable")
    coordinator = coordinator_factory(run_session=never_finishes)
    epoch = await coordinator.register()
    await CoordinationRepository(db_session).claim("machine-test", epoch, 30)
    await db_session.commit()

    coordinator._spawn(ClaimedSession(session_id=session_row.id, previous_status="runnable", previous_owner=None))
    await asyncio.sleep(0)  # let the task start
    assert coordinator.active_session_count == 1

    # A restart elsewhere bumps our epoch out from under us.
    await CoordinationRepository(db_session).register_worker("machine-test")
    await db_session.commit()

    await _drive(coordinator.heartbeat_loop(), seconds=0.2)

    assert coordinator.active_session_count == 0
    assert cancelled.is_set(), "in-flight sessions must be cancelled when the worker is fenced out"


async def test_halt_does_not_release_sessions(coordinator_factory, db_session: AsyncSession):
    """A fenced worker leaves its leases to expire rather than releasing them.
    Releasing is itself a fenced write and would be refused; leaving them means
    the next healthy worker's claim poll picks them up when `now()` passes
    `lease_until`."""
    session_row = await _make_session(db_session, status="runnable")
    coordinator = coordinator_factory(run_session=None)
    epoch = await coordinator.register()
    await CoordinationRepository(db_session).claim("machine-test", epoch, 30)
    await db_session.commit()

    await coordinator.halt()

    await db_session.refresh(session_row)
    assert session_row.status == "running"
    assert session_row.owner_id == "machine-test"


# --------------------------------------------------------------------------
# One process per worker id (claude/Bugs/DB_bugs.md #5)
# --------------------------------------------------------------------------


def test_worker_slot_makes_the_id_per_process(monkeypatch):
    from app.loop.coordinator import resolve_worker_id

    monkeypatch.delenv("FLY_MACHINE_ID", raising=False)
    monkeypatch.setenv("WORKER_ID", "agent-loop-1")
    monkeypatch.setenv("WORKER_SLOT", "2")
    assert resolve_worker_id() == "agent-loop-1-2"

    monkeypatch.delenv("WORKER_SLOT")
    assert resolve_worker_id() == "agent-loop-1", "no slot must keep today's id, or restart recovery breaks"


async def test_register_refuses_to_start_on_an_id_a_live_process_holds(
    coordinator_factory, db_session: AsyncSession
):
    """The sibling keeps heartbeating while the newcomer watches, so the
    newcomer must crash on boot instead of fencing it out."""
    from app.loop.coordinator import WorkerIdInUse

    await CoordinationRepository(db_session).register_worker("machine-test")
    await db_session.commit()

    async def live_sibling():
        # `now()` is frozen inside the test's shared transaction, so move the
        # heartbeat explicitly, as a separate live process's tick would.
        await asyncio.sleep(0.02)
        await db_session.execute(
            text("UPDATE workers SET last_heartbeat = last_heartbeat + interval '1 second' WHERE id = 'machine-test'")
        )
        await db_session.commit()

    coordinator = coordinator_factory(run_session=None, heartbeat_interval=0.05)
    sibling = asyncio.create_task(live_sibling())
    with pytest.raises(WorkerIdInUse):
        await coordinator.register()
    await sibling


async def test_register_proceeds_past_a_fresh_but_dead_predecessor(
    coordinator_factory, db_session: AsyncSession
):
    """A crash leaves a fresh heartbeat that never moves again -- that is a
    predecessor to take over from, not a sibling."""
    old_epoch = await CoordinationRepository(db_session).register_worker("machine-test")
    await db_session.commit()

    coordinator = coordinator_factory(run_session=None, heartbeat_interval=0.05)

    assert await coordinator.register() == old_epoch + 1


async def test_a_retired_worker_lets_its_successor_start_without_waiting(
    coordinator_factory, db_session: AsyncSession
):
    first = coordinator_factory(run_session=None, heartbeat_interval=30)
    await first.register()
    await first.retire()

    second = coordinator_factory(run_session=None, heartbeat_interval=30)
    # With a 30s interval, any wait at all would blow the timeout.
    await asyncio.wait_for(second.register(), timeout=2)
