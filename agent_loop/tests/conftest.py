"""
Real-Postgres fixtures for agent_loop's tests.

Deliberately a near-copy of `cloudagent_core/tests/conftest.py` rather than a
shared import: `test.sh` runs each package as its own `pytest` process with
its own rootdir (because `backend/app` and `agent_loop/app` are both top-level
packages named `app`), so there is no import path from here into that tests
directory. The repo already duplicates repositories per service for the same
reason; duplicating ~50 lines of fixture wiring is the consistent choice over
a sys.path hack or shipping test helpers inside the runtime package.

The coordination code these fixtures serve (claim / lease / fencing) is pure
SQL whose entire value is in Postgres's own concurrency semantics --
`FOR UPDATE SKIP LOCKED`, row locks, `now()` evaluation. A fake or in-memory
database would test nothing that matters.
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

_CORE_ROOT = Path(__file__).resolve().parents[2] / "cloudagent_core"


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
    asyncio.run(_create_test_database_if_missing())
    subprocess.run(
        ["uv", "run", "alembic", "-c", "alembic.ini", "upgrade", "head"],
        cwd=_CORE_ROOT,
        env={**os.environ, "DATABASE_URL": _TEST_DATABASE_URL},
        check=True,
        capture_output=True,
        text=True,
    )
    yield _TEST_DATABASE_URL


@pytest_asyncio.fixture
async def db_connection(migrated_test_db):
    """One connection per test inside one real transaction, rolled back at
    teardown -- everything nests via SAVEPOINTs and vanishes."""
    engine = create_async_engine(migrated_test_db)
    async with engine.connect() as connection:
        outer_transaction = await connection.begin()
        yield connection
        await outer_transaction.rollback()
    await engine.dispose()


@pytest.fixture
def db_session_factory(db_connection):
    return async_sessionmaker(
        bind=db_connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )


@pytest_asyncio.fixture
async def db_session(db_session_factory):
    async with db_session_factory() as session:
        yield session
