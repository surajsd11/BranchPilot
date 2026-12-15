"""Real-Postgres fixtures for backend tests, imported by conftest.py.

Same shape as `cloudagent_core/tests/conftest.py` and `agent_loop/tests/`.
Kept in its own module so `conftest.py` stays focused on the environment
variables `app.main` needs at import time.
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


async def _create_test_database_if_missing() -> None:
    conn = await asyncpg.connect(_ADMIN_DATABASE_URL)
    try:
        await conn.execute(f"CREATE DATABASE {_TEST_DB_NAME}")
    except asyncpg.exceptions.DuplicateDatabaseError:
        pass
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def migrated_test_db():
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
    engine = create_async_engine(migrated_test_db)
    async with engine.connect() as connection:
        outer = await connection.begin()
        yield connection
        await outer.rollback()
    await engine.dispose()


@pytest.fixture
def db_session_factory(db_connection):
    return async_sessionmaker(bind=db_connection, expire_on_commit=False, join_transaction_mode="create_savepoint")


@pytest_asyncio.fixture
async def db_session(db_session_factory):
    async with db_session_factory() as session:
        yield session
