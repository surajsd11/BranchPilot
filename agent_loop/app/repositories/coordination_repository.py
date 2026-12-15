"""
Claim / heartbeat / lease -- the Postgres-authoritative replacement for
`loop/ownership.py`'s four Redis key families (claude/NewArchitecture.md §5).

The whole coordination layer is this file plus one WHERE clause in
`EventRepository.append`. There is no registry, no routing table, no instance
discovery, no load counter and no crash-recovery sweep, because:

- **Work is pulled, not pushed.** `claim()` is a standard Postgres queue
  (`FOR UPDATE SKIP LOCKED`), so N workers polling concurrently never contend
  -- they take different rows. Backend no longer has to find anybody.
- **A crashed owner is not a special case.** Its `lease_until` simply falls
  into the past, and the *same* claim query that picks up fresh work picks it
  up too. Nothing polls for the expiry: `lease_until < now()` is a predicate
  evaluated at read time, not an event someone has to notice. That is the
  single biggest difference from a Redis TTL, and it is what deletes
  `CrashRecoverySweep`.
- **Heartbeat is per-worker, not per-session.** Two statements every 10s
  regardless of how many sessions this process holds, because
  `renew_leases()`'s `WHERE owner_id = :worker_id` matches all of them at
  once. O(workers), not O(sessions).
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class ClaimedSession:
    session_id: uuid.UUID
    # The status this row held *before* we claimed it. 'runnable' is a clean
    # start; 'running' means we just took over from an owner whose lease
    # expired -- i.e. a crash -- and the caller must run the recovery path
    # (rebuild the sandbox, tell the model what happened, write an
    # unknown-outcome tool_result for whatever was in flight). See §7.4.
    previous_status: str
    previous_owner: str | None

    @property
    def is_takeover(self) -> bool:
        return self.previous_status == "running"


class CoordinationRepository:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def register_worker(self, worker_id: str, url: str | None = None) -> int:
        """Bump this worker's epoch and return the new value.

        Worker ids are the platform's own stable machine identity
        (`FLY_MACHINE_ID`), so a crashed-and-restarted process comes back with
        *the same id as its own zombie*. The epoch is what tells them apart:
        after this runs, the previous incarnation's heartbeat
        (`WHERE id = :id AND epoch = <old>`) matches zero rows, which is how it
        finds out it is stale -- from a statement it was already running, with
        no extra probe.
        """
        result = await self._db.execute(
            text(
                """
                INSERT INTO workers (id, epoch, last_heartbeat, url)
                VALUES (:worker_id, 1, now(), :url)
                ON CONFLICT (id) DO UPDATE
                    SET epoch = workers.epoch + 1, last_heartbeat = now(), url = EXCLUDED.url
                RETURNING epoch
                """
            ),
            {"worker_id": worker_id, "url": url},
        )
        return result.scalar_one()

    async def heartbeat_snapshot(self, worker_id: str) -> tuple[object, float] | None:
        """`(last_heartbeat, age_seconds)` for this id, or None if it has never
        registered. Used only at startup, to tell a dead predecessor (whose
        heartbeat stays put) from a live sibling on the same id (whose
        heartbeat moves) -- see WorkerCoordinator.register."""
        result = await self._db.execute(
            text(
                """
                SELECT last_heartbeat, extract(epoch FROM now() - last_heartbeat) AS age
                  FROM workers WHERE id = :worker_id
                """
            ),
            {"worker_id": worker_id},
        )
        row = result.one_or_none()
        return None if row is None else (row.last_heartbeat, float(row.age))

    async def retire_worker(self, worker_id: str, epoch: int) -> None:
        """Mark a cleanly-stopping incarnation as not alive, so its successor's
        startup guard has nothing to wait out. Fenced on epoch: a superseded
        zombie must not reach into its successor's row."""
        await self._db.execute(
            text(
                """
                UPDATE workers SET last_heartbeat = to_timestamp(0)
                 WHERE id = :worker_id AND epoch = :epoch
                """
            ),
            {"worker_id": worker_id, "epoch": epoch},
        )

    async def release_predecessor_sessions(self, worker_id: str, epoch: int) -> int:
        """Free whatever this worker's *previous* incarnation still held.

        Bumping the epoch alone does not do this: those session rows still
        carry `owner_epoch = <old>` and a `lease_until` that may be a full
        lease in the future, so without this they would sit unclaimable until
        it expired. A process starting on machine X proves the previous
        process on machine X is gone, which is what makes reclaiming them
        immediately safe -- and it is the whole reason restart recovery is
        instant rather than lease-length.
        """
        result = await self._db.execute(
            text(
                """
                UPDATE sessions
                   SET status = 'runnable', owner_id = NULL, owner_epoch = NULL,
                       lease_until = NULL, updated_at = now()
                 WHERE owner_id = :worker_id
                   AND owner_epoch < :epoch
                   AND status = 'running'
                """
            ),
            {"worker_id": worker_id, "epoch": epoch},
        )
        return result.rowcount

    async def claim(self, worker_id: str, epoch: int, lease_seconds: int) -> ClaimedSession | None:
        """Take one session off the queue, or return None if there is none.

        Both branches of the WHERE matter. `status = 'runnable'` is fresh work;
        `status = 'running' AND lease_until < now()` is a session whose owner
        stopped renewing -- a crash. Handling them in one query is what makes
        recovery ordinary rather than a separate subsystem.

        The CTE exists because plain `RETURNING` gives you the *new* column
        values, so there is no other way to see who held the row before us --
        and `previous_status` is exactly what the caller branches on to decide
        whether this is a clean start or a takeover.

        `blocked` is deliberately absent: a session waiting on a human has no
        work to claim.
        """
        result = await self._db.execute(
            text(
                """
                WITH candidate AS (
                    SELECT id, owner_id AS previous_owner, status AS previous_status
                      FROM sessions
                     WHERE status = 'runnable'
                        OR (status = 'running' AND lease_until < now())
                     ORDER BY updated_at
                     LIMIT 1
                     FOR UPDATE SKIP LOCKED
                )
                UPDATE sessions s
                   SET status      = 'running',
                       owner_id    = :worker_id,
                       owner_epoch = :epoch,
                       lease_until = now() + make_interval(secs => :lease_seconds),
                       crash_count = s.crash_count
                                   + CASE WHEN c.previous_status = 'running' THEN 1 ELSE 0 END,
                       updated_at  = now()
                  FROM candidate c
                 WHERE s.id = c.id
                RETURNING s.id, c.previous_owner, c.previous_status
                """
            ),
            {"worker_id": worker_id, "epoch": epoch, "lease_seconds": lease_seconds},
        )
        row = result.one_or_none()
        if row is None:
            return None
        return ClaimedSession(session_id=row.id, previous_owner=row.previous_owner, previous_status=row.previous_status)

    async def heartbeat_worker(self, worker_id: str, epoch: int) -> bool:
        """Prove this incarnation is alive. False means we have been superseded.

        Call this *before* `renew_leases` and stop everything if it returns
        False -- otherwise a zombie whose epoch was bumped by its successor
        would go on renewing the leases its own session rows still name it on.
        """
        result = await self._db.execute(
            text("UPDATE workers SET last_heartbeat = now() WHERE id = :worker_id AND epoch = :epoch"),
            {"worker_id": worker_id, "epoch": epoch},
        )
        return result.rowcount > 0

    async def renew_leases(self, worker_id: str, epoch: int, lease_seconds: int) -> int:
        """Push `lease_until` forward on *every* session this worker owns, in
        one statement. This is the O(workers)-not-O(sessions) property: the
        cost is two writes per 10s per process whether it holds one session or
        two hundred."""
        result = await self._db.execute(
            text(
                """
                UPDATE sessions
                   SET lease_until = now() + make_interval(secs => :lease_seconds)
                 WHERE owner_id = :worker_id AND owner_epoch = :epoch
                """
            ),
            {"worker_id": worker_id, "epoch": epoch, "lease_seconds": lease_seconds},
        )
        return result.rowcount

    async def release(self, session_id: uuid.UUID, worker_id: str, epoch: int, status: str) -> bool:
        """Give a session back when a turn ends, moving it to its resting
        state (`idle`, `blocked`, `done`, `failed`).

        Fenced like every other write: if we no longer own this row at this
        epoch, someone else has taken it and we must not stomp their status.
        """
        result = await self._db.execute(
            text(
                """
                UPDATE sessions
                   SET status = :status, owner_id = NULL, owner_epoch = NULL,
                       lease_until = NULL, updated_at = now()
                 WHERE id = :session_id AND owner_id = :worker_id AND owner_epoch = :epoch
                """
            ),
            {"session_id": session_id, "worker_id": worker_id, "epoch": epoch, "status": status},
        )
        return result.rowcount > 0

    async def record_checkpoint(
        self, session_id: uuid.UUID, worker_id: str, epoch: int, *, head_commit: str
    ) -> bool:
        """Record the last commit that made it to the git remote.

        Fenced like every other write. This is the single most important field
        for recovery: a rebuilt sandbox clones the branch at *this* SHA, so it
        is the boundary between "work that survived" and "work the sandbox
        uniquely owned when it died."
        """
        result = await self._db.execute(
            text(
                """
                UPDATE sessions SET head_commit = :head_commit, updated_at = now()
                 WHERE id = :session_id AND owner_id = :worker_id AND owner_epoch = :epoch
                """
            ),
            {"session_id": session_id, "worker_id": worker_id, "epoch": epoch, "head_commit": head_commit},
        )
        return result.rowcount > 0

    async def record_base_commit(
        self, session_id: uuid.UUID, worker_id: str, epoch: int, *, base_commit: str
    ) -> bool:
        """What this session's branch was cut from -- set once, at branch
        creation. Makes the cumulative diff (`git diff base..HEAD`) computable
        against the git host, so the workspace view keeps working even when the
        sandbox that produced it is gone."""
        result = await self._db.execute(
            text(
                """
                UPDATE sessions SET base_commit = :base_commit, updated_at = now()
                 WHERE id = :session_id AND owner_id = :worker_id AND owner_epoch = :epoch
                """
            ),
            {"session_id": session_id, "worker_id": worker_id, "epoch": epoch, "base_commit": base_commit},
        )
        return result.rowcount > 0

    async def live_workers(self, stale_after_seconds: int) -> list[str]:
        """Observability only -- nothing routes on this any more. A dead
        worker's row simply stops matching the predicate, so unlike the Redis
        `agent_loop:instances` SET there are no stale members to reconcile."""
        result = await self._db.execute(
            text(
                """
                SELECT id FROM workers
                 WHERE last_heartbeat > now() - make_interval(secs => :stale_after_seconds)
                 ORDER BY id
                """
            ),
            {"stale_after_seconds": stale_after_seconds},
        )
        return [row.id for row in result]
