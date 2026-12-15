"""
Event-log retention (claude/NewArchitecture.md §4.5,
`services/event_retention.py`).

The risky direction here is deleting too much, not too little -- a sweep that
under-deletes costs disk, one that over-deletes costs a user their session
history. So most of these assert what retention must *not* touch.
"""

import itertools

import pytest
from cloudagent_core.db.models import Event, GithubInstallation, Repo, Session, ToolOutput, User
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.event_retention import EventRetention

_ids = itertools.count(800_000)


async def _session_with_rows(db: AsyncSession, *, status: str, age_days: int) -> Session:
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

    db.add_all(
        [
            Event(session_id=row.id, seq=1, type="user_msg", payload=[{"type": "text", "text": "hi"}]),
            Event(session_id=row.id, seq=2, type="tool_result", payload=[{"type": "tool_result"}]),
            ToolOutput(session_id=row.id, seq=2, content="a very long build log" * 100),
        ]
    )
    await db.commit()

    # `updated_at` has an onupdate trigger in the ORM, so age it with raw SQL.
    await db.execute(
        text("UPDATE sessions SET updated_at = now() - make_interval(days => :d) WHERE id = :id"),
        {"d": age_days, "id": row.id},
    )
    await db.commit()
    return row


async def _counts(db: AsyncSession, session_id) -> tuple[int, int]:
    events = await db.scalar(text("SELECT count(*) FROM events WHERE session_id = :s"), {"s": session_id})
    outputs = await db.scalar(text("SELECT count(*) FROM tool_outputs WHERE session_id = :s"), {"s": session_id})
    return events, outputs


def _retention(session_factory, **kwargs) -> EventRetention:
    kwargs.setdefault("tool_output_retention_days", 30)
    kwargs.setdefault("event_retention_days", 0)
    return EventRetention(session_factory, **kwargs)


async def test_tool_outputs_are_purged_for_long_finished_sessions(
    db_session: AsyncSession, db_session_factory
):
    """The bulk of the bytes goes; the transcript stays. `events.payload` still
    carries the truncated content the model actually saw, so only 'expand this
    build log' degrades."""
    row = await _session_with_rows(db_session, status="done", age_days=60)

    await _retention(db_session_factory).sweep_once()

    events, outputs = await _counts(db_session, row.id)
    assert outputs == 0
    assert events == 2, "the conversation itself must survive tool-output retention"


async def test_events_are_not_deleted_by_default(db_session: AsyncSession, db_session_factory):
    """Deleting a session's history is a product decision, not an operational
    one, so it stays off until someone turns it on deliberately."""
    row = await _session_with_rows(db_session, status="done", age_days=9999)

    await _retention(db_session_factory).sweep_once()

    events, _ = await _counts(db_session, row.id)
    assert events == 2


async def test_events_are_deleted_when_the_window_is_configured(
    db_session: AsyncSession, db_session_factory
):
    row = await _session_with_rows(db_session, status="done", age_days=400)

    await _retention(db_session_factory, event_retention_days=365).sweep_once()

    events, _ = await _counts(db_session, row.id)
    assert events == 0


@pytest.mark.parametrize("status", ["idle", "blocked", "running", "runnable"])
async def test_sessions_that_are_not_finished_are_never_touched(
    db_session: AsyncSession, db_session_factory, status: str
):
    """`idle` and `blocked` look dormant but are both resumable -- reaping a
    session someone was about to continue is the worst version of this bug."""
    row = await _session_with_rows(db_session, status=status, age_days=9999)

    await _retention(db_session_factory, event_retention_days=1).sweep_once()

    assert await _counts(db_session, row.id) == (2, 1)


async def test_recently_finished_sessions_are_left_alone(db_session: AsyncSession, db_session_factory):
    row = await _session_with_rows(db_session, status="done", age_days=5)

    await _retention(db_session_factory, tool_output_retention_days=30).sweep_once()

    assert await _counts(db_session, row.id) == (2, 1)


async def test_a_disabled_window_deletes_nothing(db_session: AsyncSession, db_session_factory):
    row = await _session_with_rows(db_session, status="done", age_days=9999)

    deleted = await _retention(
        db_session_factory, tool_output_retention_days=0, event_retention_days=0
    ).sweep_once()

    assert deleted == (0, 0)
    assert await _counts(db_session, row.id) == (2, 1)


async def test_each_tick_is_bounded(db_session: AsyncSession, db_session_factory):
    """Deliberately capped: an unbounded delete would take a very large number
    of row locks in one transaction the first time it met a real backlog, and
    hold them for the duration. The backlog drains over ticks instead."""
    rows = [await _session_with_rows(db_session, status="done", age_days=60) for _ in range(3)]

    retention = _retention(db_session_factory, sessions_per_tick=1)
    await retention.sweep_once()

    remaining = [(await _counts(db_session, r.id))[1] for r in rows]
    assert sum(remaining) == 2, "only one session's outputs should go per tick"

    await retention.sweep_once()
    await retention.sweep_once()
    assert sum([(await _counts(db_session, r.id))[1] for r in rows]) == 0, "successive ticks drain the backlog"
