"""
Shared fixtures for cloudagent_core's tests.

Two things every test here needs kept hermetic:

1. Env vars -- CoreSettings requires DATABASE_URL/GITHUB_APP_ID/
   GITHUB_APP_PRIVATE_KEY_PATH with no defaults. Tests must never read the
   real .env at the repo root (that points at the dev database and the
   real GitHub App private key in secrets/) -- `_test_env` below sets
   throwaway values before anything constructs a `CoreSettings()`, and
   since pytest's rootdir for this package is `cloudagent_core/` (see
   pyproject.toml's `pythonpath`), there's no local `.env` here for
   pydantic-settings to fall back to anyway.
2. A real Postgres test database -- `docker-compose.yml`'s `postgres`
   service, assumed already running locally (`docker compose up -d`),
   but a *separate* database on it (`cloudagent_test`, created on demand
   below) so tests never touch the dev database's actual data. Migrated
   once per test session via a real `alembic upgrade head` subprocess
   (mirrors dev.sh exactly), then each test gets its own transaction
   rolled back at teardown -- see `db_session` below.
"""

import asyncio
import os
import subprocess
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_ADMIN_DATABASE_URL = "postgresql://cloudagent:cloudagent@localhost:5432/cloudagent"
_TEST_DB_NAME = "cloudagent_test"
_TEST_DATABASE_URL = f"postgresql+asyncpg://cloudagent:cloudagent@localhost:5432/{_TEST_DB_NAME}"

_PACKAGE_ROOT = Path(__file__).resolve().parents[1]  # cloudagent_core/


@pytest.fixture(scope="session", autouse=True)
def _test_env():
    os.environ["DATABASE_URL"] = _TEST_DATABASE_URL
    os.environ["GITHUB_APP_ID"] = "123456"
    os.environ["GITHUB_APP_PRIVATE_KEY_PATH"] = "/nonexistent-unused-by-default.pem"
    yield


async def _create_test_database_if_missing() -> None:
    conn = await asyncpg.connect(_ADMIN_DATABASE_URL)
    try:
        await conn.execute(f"CREATE DATABASE {_TEST_DB_NAME}")
    except asyncpg.exceptions.DuplicateDatabaseError:
        pass
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def migrated_test_db(_test_env):
    """Session-scoped: create `cloudagent_test` if it doesn't exist yet,
    then apply every migration exactly once (real `alembic upgrade head`,
    same command dev.sh runs) rather than each test paying that cost, or
    -- worse -- tests running against a schema Alembic doesn't actually
    produce."""
    asyncio.run(_create_test_database_if_missing())
    subprocess.run(
        ["uv", "run", "alembic", "-c", "alembic.ini", "upgrade", "head"],
        cwd=_PACKAGE_ROOT,
        env={**os.environ, "DATABASE_URL": _TEST_DATABASE_URL},
        check=True,
        capture_output=True,
        text=True,
    )
    yield _TEST_DATABASE_URL


@pytest_asyncio.fixture
async def db_connection(migrated_test_db):
    """One connection per test, holding one outer (real) transaction that
    gets rolled back at teardown -- everything a test does, no matter how
    many `AsyncSession`s it opens against `db_session_factory` below, nests
    inside this single transaction via SAVEPOINTs and vanishes when it
    rolls back. Real Postgres semantics, not a fake/in-memory DB."""
    engine = create_async_engine(migrated_test_db)
    async with engine.connect() as connection:
        outer_transaction = await connection.begin()
        yield connection
        await outer_transaction.rollback()
    await engine.dispose()


@pytest.fixture
def db_session_factory(db_connection):
    """A real `async_sessionmaker`, bound to this test's single connection
    -- the exact shape `db_session_scope` (and every repository
    constructor) expects. `join_transaction_mode="create_savepoint"` is
    what lets code under test call `session.commit()`/`session.rollback()`
    freely (exactly what `db_session_scope` does) while still nesting
    inside `db_connection`'s outer transaction: each commit releases a
    SAVEPOINT into the parent instead of committing for real, so
    `db_connection`'s final rollback still discards everything."""
    return async_sessionmaker(
        bind=db_connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )


@pytest_asyncio.fixture
async def db_session(db_session_factory):
    """A single ready-to-use session, for tests that just need to set up
    or assert on rows rather than exercise `db_session_scope` itself."""
    async with db_session_factory() as session:
        yield session
