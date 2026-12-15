"""
Async SQLAlchemy engine and session-factory helpers.

Naming heads-up (same note as in models.py): "session" here means
SQLAlchemy's unit-of-work object -- a live DB connection plus a batch of
pending changes -- not our own `Session` ORM model. The two concepts
share a name by SQLAlchemy convention, not by our choice.

Both `backend` and `agent_loop` build their *own* engine by calling
`create_engine(their_own_settings.database_url)`, but both engines point
at the same schema defined in `models.py`. This module only provides the
plumbing; it holds no state of its own.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def create_engine(database_url: str, *, pool_size: int = 10, max_overflow: int = 5) -> AsyncEngine:
    """Pool sizing here is a throughput decision, and the intuitive direction
    is the wrong one.

    `QueuePool` does **not** queue when concurrency exceeds `pool_size`. It
    opens a brand-new connection (up to `+max_overflow`) and *closes it again*
    when the request finishes. Postgres forks a backend process per connection,
    so measured on an M2 with a local Docker Postgres that costs **~17ms** --
    against a query that takes 0.2ms. Only once `pool_size + max_overflow` are
    all checked out does anything actually wait.

    So an undersized pool does not conserve connections, it converts almost
    every request into a connection setup. Measured on `GET /api/sessions` at
    concurrency 8:

        pool_size=2   ->  p50 4.7ms, p95 17.9ms, 1188 req/s
        pool_size=20  ->  p50 3.7ms, p95  4.1ms, 2075 req/s

    The p95 collapse is the churn disappearing -- 17.9ms was one connection
    establishment showing up in the tail of every request unlucky enough to
    need one.

    Size this to cover the concurrency ONE process sees, then check the
    product: `(pool_size + max_overflow) x process_count` must stay under the
    server's `max_connections`. With 4 uvicorn workers plus agent_loop, the
    defaults here come to 5 x 15 = 75 against a default 100. Callers pass
    `settings.db_pool_size` / `db_max_overflow` so a deployment can tune it
    without a code change. Revisit alongside PgBouncer
    (claude/NewArchitecture.md §10.4), which decouples process count from real
    connection count and makes this arithmetic go away.

    `pool_pre_ping` is deliberately off: it issues a `SELECT 1` before handing
    out *every* pooled connection, which measured ~0.8ms per request here for
    a check that only matters after a connection has gone stale. `pool_recycle`
    covers that case instead by retiring connections before anything upstream
    is likely to have dropped them, at zero per-request cost.
    """
    return create_async_engine(
        database_url,
        echo=False,  # flip to True locally if you want every generated SQL statement printed
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=False,
        pool_recycle=300,  # retire connections after 5 min rather than probing each checkout
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        engine,
        # By default SQLAlchemy "expires" (forgets) every loaded attribute
        # on an object right after a commit, forcing a re-fetch on next
        # access. That's surprising in a request/response cycle where you
        # commonly want to read an object's fields *after* committing it
        # (e.g. to build the JSON response). Turning this off trades a
        # small staleness risk for a lot less confusion -- fine at this
        # project's scale (single-writer-per-request), per
        # Requirements/requirements.md NFR-10.
        expire_on_commit=False,
    )


@asynccontextmanager
async def db_session_scope(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Open a session, commit if the `with` block finishes cleanly, roll
    back if it raises. This is the thing FastAPI's `Depends(get_db)`
    wraps in backend/app/dependencies.py -- every request gets exactly one
    of these, and it's guaranteed to either commit or roll back, never
    left half-applied."""
    async with session_factory() as db:
        try:
            yield db
            await db.commit()
        except Exception:
            await db.rollback()
            raise
