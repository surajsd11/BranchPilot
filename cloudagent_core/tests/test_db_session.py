"""db_session_scope: commits on a clean exit, rolls back on exception --
against real Postgres (a temp table scoped to the test's own connection,
so no migration/model dependency is needed for this file specifically).
"""

import pytest
from cloudagent_core.db.session import db_session_scope
from sqlalchemy import text


@pytest.fixture
async def scratch_table(db_connection):
    """A real temp table, created inside the test's own (uncommitted)
    outer transaction -- visible to every SAVEPOINT-nested session opened
    against the same connection afterward, and gone the moment that outer
    transaction rolls back at teardown. No explicit cleanup needed, and it
    can't collide with anything migrations manage."""
    await db_connection.execute(text("CREATE TEMPORARY TABLE scratch (id integer)"))


@pytest.mark.usefixtures("scratch_table")
async def test_commits_on_clean_exit(db_session_factory):
    async with db_session_scope(db_session_factory) as db:
        await db.execute(text("INSERT INTO scratch (id) VALUES (1)"))

    async with db_session_factory() as verify_session:
        result = await verify_session.execute(text("SELECT id FROM scratch"))
        assert result.scalars().all() == [1]


@pytest.mark.usefixtures("scratch_table")
async def test_rolls_back_on_exception_and_reraises(db_session_factory):
    class _Boom(Exception):
        pass

    with pytest.raises(_Boom):
        async with db_session_scope(db_session_factory) as db:
            await db.execute(text("INSERT INTO scratch (id) VALUES (1)"))
            raise _Boom("something failed mid-transaction")

    async with db_session_factory() as verify_session:
        result = await verify_session.execute(text("SELECT id FROM scratch"))
        assert result.scalars().all() == []
