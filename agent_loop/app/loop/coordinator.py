"""
The process-level coordinator: epoch registration, the heartbeat, and the
claim poll (claude/NewArchitecture.md §5.2.1, §5.3).

This replaces `loop/ownership.py` wholesale. What is gone, and why:

- **The instance registry** (`agent_loop:instances` + per-instance heartbeat
  keys holding a URL). Nothing addresses anything any more, so nobody needs to
  discover anybody. Backend appends to the log and sets `runnable`; whichever
  worker polls next picks it up.
- **The load counter** (`agent_loop:load:{id}`). `FOR UPDATE SKIP LOCKED` does
  the balancing, and `_at_capacity()` gives real backpressure -- a saturated
  worker simply stops polling and rows wait in `runnable`. The old push model
  could not do that: backend picked "least loaded" and pushed regardless.
- **`CrashRecoverySweep`.** An expired lease is not an event anyone has to
  notice; `lease_until < now()` is a predicate the ordinary claim query already
  evaluates. The sweep's cost was O(instances x sessions) every 15s. This is
  O(workers).
- **The per-session renewal tasks.** One heartbeat per *process* renews every
  session it owns in a single statement.

There is exactly one poll in this design, and it scales with workers rather
than sessions. See §6.5 for why the per-session inbox poll the source notes
suggested is deliberately not built.
"""

import asyncio
import logging
import os
import random
import uuid

from cloudagent_core.db.session import db_session_scope

from app.repositories.coordination_repository import ClaimedSession, CoordinationRepository

logger = logging.getLogger(__name__)


def resolve_worker_id() -> str:
    """This worker's *stable* identity across restarts.

    Stability is the whole point: `release_predecessor_sessions` frees a dead
    incarnation's sessions by matching on the same id at a lower epoch. With a
    fresh id every boot that never matches, so a restart leaves its sessions
    pinned until their lease expires (30s of a user staring at nothing), and
    every restart leaks another `workers` row that nothing ever cleans up.

    Resolution order:

    - `WORKER_ID`, for anywhere without a platform-supplied machine identity.
      The Azure compose deployment sets this, because otherwise it would fall
      through to the random branch below and lose restart recovery entirely.
    - `FLY_MACHINE_ID`, which Fly Machines provides and keeps stable.
    - A random local id, for development only.

    Whatever supplies it, exactly one process may use a given id at a time --
    see agent_loop/Dockerfile for why this service runs single-process.

    `WORKER_SLOT`, when set, is appended. Both sources above are per-machine
    or per-deployment, not per-process: `docker compose --scale agent_loop=5`
    hands all five containers the same `WORKER_ID` from `.env.prod`, and N
    processes on one id fence each other out until one survives (claude/
    Bugs/DB_bugs.md #5). The suffix must be a *stable ordinal* supplied by
    the supervisor (0..N-1), never a PID: a PID changes on restart, which
    would lose exactly the restart recovery this function exists for.
    """
    base = os.environ.get("WORKER_ID") or os.environ.get("FLY_MACHINE_ID")
    if base is None:
        return f"local-{uuid.uuid4().hex[:8]}"
    slot = os.environ.get("WORKER_SLOT")
    return f"{base}-{slot}" if slot else base


class WorkerIdInUse(RuntimeError):
    """Another live process is already heartbeating under this worker id."""


class PollBackoff:
    """Exponential backoff with jitter for the claim poll.

    The property that makes polling defensible here: the rate is high exactly
    when polls are productive and low exactly when they would be waste. A busy
    worker pins at `minimum` and every query returns a row; an idle one decays
    to `maximum` and queries rarely.

    Jitter is not decoration -- workers that start together stay synchronized
    and hammer the queue head in lockstep. `SKIP LOCKED` handles that
    correctly, but there is no reason to manufacture the contention.
    """

    def __init__(self, minimum: float, maximum: float, jitter: float = 0.2) -> None:
        self._minimum = minimum
        self._maximum = maximum
        self._jitter = jitter
        self._interval = minimum

    def on_work_found(self) -> None:
        self._interval = self._minimum

    def on_idle(self) -> None:
        self._interval = min(self._interval * 2, self._maximum)

    @property
    def interval(self) -> float:
        return self._interval

    def next_delay(self) -> float:
        spread = self._interval * self._jitter
        return max(0.0, self._interval + random.uniform(-spread, spread))


class WorkerCoordinator:
    """Owns this process's identity and its two background loops."""

    def __init__(
        self,
        session_factory,
        run_session,
        *,
        worker_id: str | None = None,
        public_url: str | None = None,
        lease_seconds: int = 30,
        heartbeat_interval: float = 10.0,
        poll_minimum: float = 0.05,
        poll_maximum: float = 2.0,
        max_concurrent_sessions: int = 25,
    ) -> None:
        self._session_factory = session_factory
        # Injected rather than imported so this module stays testable without
        # dragging in E2B, Anthropic and the whole SessionWorker graph.
        self._run_session = run_session
        self.worker_id = worker_id or resolve_worker_id()
        self.public_url = public_url
        self.epoch: int | None = None
        self._lease_seconds = lease_seconds
        self._heartbeat_interval = heartbeat_interval
        self._backoff = PollBackoff(poll_minimum, poll_maximum)
        self._max_concurrent = max_concurrent_sessions
        self._running: dict[uuid.UUID, asyncio.Task] = {}
        self._halted = asyncio.Event()

    # -- startup ----------------------------------------------------------

    async def register(self) -> int:
        """Bump our epoch, then free whatever our previous incarnation held.

        Both halves matter and they do different jobs. The epoch bump is what
        lets a surviving zombie *detect* that it is stale (its heartbeat starts
        matching zero rows). The release is what makes recovery *instant* --
        without it those sessions keep a `lease_until` that may be a full lease
        in the future, and sit unclaimable until it passes.
        """
        await self._refuse_if_id_is_live()
        async with db_session_scope(self._session_factory) as db:
            coordination = CoordinationRepository(db)
            self.epoch = await coordination.register_worker(self.worker_id, self.public_url)
            freed = await coordination.release_predecessor_sessions(self.worker_id, self.epoch)
        if freed:
            logger.info(
                "worker %s epoch %s: released %d session(s) held by a previous incarnation",
                self.worker_id,
                self.epoch,
                freed,
            )
        return self.epoch

    async def _refuse_if_id_is_live(self) -> None:
        """Crash on boot rather than silently fence out a live sibling.

        Two processes on one id do not error -- they quietly destroy each
        other (claude/Bugs/DB_bugs.md #5). The newer one's epoch bump fences
        the older one, which halts at its next heartbeat, and the newer one's
        `release_predecessor_sessions` yanks the older one's sessions back to
        `runnable` mid-turn. The only symptom is throughput that does not
        grow when capacity is added.

        A fresh heartbeat alone cannot tell the two cases apart: a process
        that crashed a few seconds ago left one too. What separates them is
        whether it *keeps moving*. So when it is fresh, wait out one
        heartbeat interval and look again. A dead predecessor's stays put
        and we proceed; a live sibling's has moved and we refuse to start.
        That wait is paid only after a crash -- a clean shutdown calls
        `retire()`, which backdates the heartbeat so the successor proceeds
        at once -- and it is well inside the lease, so crash recovery stays
        faster than the lease expiry it replaces.
        """
        async with db_session_scope(self._session_factory) as db:
            before = await CoordinationRepository(db).heartbeat_snapshot(self.worker_id)
        if before is None or before[1] > self._heartbeat_interval * 2:
            return
        await asyncio.sleep(self._heartbeat_interval * 1.5)
        async with db_session_scope(self._session_factory) as db:
            after = await CoordinationRepository(db).heartbeat_snapshot(self.worker_id)
        if after is not None and after[0] != before[0]:
            raise WorkerIdInUse(
                f"worker id {self.worker_id!r} is already in use by a live process. Each agent_loop "
                "process needs its own id: set a distinct WORKER_SLOT (0..N-1) per replica."
            )

    async def retire(self) -> None:
        """Clean shutdown: tell the next incarnation we are really gone, so
        its startup guard has nothing to wait out."""
        if self.epoch is None:
            return
        try:
            async with db_session_scope(self._session_factory) as db:
                await CoordinationRepository(db).retire_worker(self.worker_id, self.epoch)
        except Exception:
            # Best-effort: failing here only costs the successor one
            # heartbeat interval of waiting at boot.
            logger.exception("could not retire worker %s", self.worker_id)

    # -- the two loops ----------------------------------------------------

    async def heartbeat_loop(self) -> None:
        while not self._halted.is_set():
            await asyncio.sleep(self._heartbeat_interval)
            try:
                async with db_session_scope(self._session_factory) as db:
                    coordination = CoordinationRepository(db)
                    # Order is load-bearing. If our epoch has been superseded
                    # this matches zero rows -- and we must find that out
                    # *before* renewing leases, because the session rows still
                    # name us at our old epoch, so a zombie that skipped this
                    # check would happily keep its own dead leases alive.
                    if not await coordination.heartbeat_worker(self.worker_id, self.epoch):
                        logger.error(
                            "worker %s epoch %s has been superseded -- halting", self.worker_id, self.epoch
                        )
                        await self.halt()
                        return
                    await coordination.renew_leases(self.worker_id, self.epoch, self._lease_seconds)
            except Exception:
                # A failed heartbeat tick is not fatal on its own -- the lease
                # has slack for several misses precisely so a transient blip
                # doesn't hand our sessions away. Log and try again.
                logger.exception("heartbeat tick failed for worker %s", self.worker_id)

    async def claim_loop(self) -> None:
        while not self._halted.is_set():
            if self._at_capacity():
                # Backpressure: stop taking work and let rows wait in
                # `runnable` for whoever frees up first.
                await asyncio.sleep(self._backoff.interval)
                continue
            try:
                claimed = await self._claim_one()
            except Exception:
                logger.exception("claim poll failed for worker %s", self.worker_id)
                self._backoff.on_idle()
                await asyncio.sleep(self._backoff.next_delay())
                continue

            if claimed is None:
                self._backoff.on_idle()
            else:
                self._spawn(claimed)
                self._backoff.on_work_found()
            await asyncio.sleep(self._backoff.next_delay())

    async def _claim_one(self) -> ClaimedSession | None:
        async with db_session_scope(self._session_factory) as db:
            return await CoordinationRepository(db).claim(self.worker_id, self.epoch, self._lease_seconds)

    # -- session lifecycle ------------------------------------------------

    def _at_capacity(self) -> bool:
        return len(self._running) >= self._max_concurrent

    def _spawn(self, claimed: ClaimedSession) -> None:
        if claimed.is_takeover:
            logger.info(
                "worker %s took over session %s from %s (crashed owner)",
                self.worker_id,
                claimed.session_id,
                claimed.previous_owner,
            )
        task = asyncio.create_task(self._run_and_release(claimed))
        # `asyncio.create_task` keeps only a weak reference; without this the
        # cyclic GC can reap a task driving an entire session mid-run, with no
        # exception and no log line. Same trap `ownership.spawn_owned_session`
        # documents.
        self._running[claimed.session_id] = task
        task.add_done_callback(lambda _t, sid=claimed.session_id: self._running.pop(sid, None))

    async def _run_and_release(self, claimed: ClaimedSession) -> None:
        try:
            await self._run_session(claimed, self.worker_id, self.epoch)
        except Exception:
            logger.exception("session %s ended with an unhandled error", claimed.session_id)

    async def halt(self) -> None:
        """Stop taking work and abandon what we hold.

        Deliberately does *not* release the sessions: a halted worker has been
        fenced, which means it can no longer prove it owns anything, and a
        release is itself a fenced write that would (correctly) be refused.
        Leaving the leases to expire is the right outcome -- the next claim
        poll from a healthy worker picks them up.
        """
        self._halted.set()
        for task in list(self._running.values()):
            task.cancel()
        self._running.clear()

    @property
    def active_session_count(self) -> int:
        return len(self._running)
