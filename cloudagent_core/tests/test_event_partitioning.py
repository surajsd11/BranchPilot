"""
The partitioning of `events` / `tool_outputs` (migration 54379e39ded1,
claude/NewArchitecture.md §4.5).

Every assertion here is a property that would regress **silently**. Nothing
fails loudly if the partition key changes, if the primary key quietly loses a
column, or if the planner stops pruning -- the system keeps working and just
gets slower, or stops enforcing a guarantee other code depends on. So they are
pinned here rather than trusted.
"""

import itertools
import uuid

import pytest
from cloudagent_core.db.models import Event, GithubInstallation, Repo, Session, ToolOutput, User
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

_ids = itertools.count(700_000)

EXPECTED_PARTITIONS = 16


async def _make_session(db: AsyncSession) -> Session:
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
    row = Session(user=user, repo=repo, base_branch="main")
    db.add_all([user, installation, repo, row])
    await db.commit()
    return row


@pytest.mark.parametrize("table", ["events", "tool_outputs"])
async def test_table_is_hash_partitioned_on_session_id(db_session: AsyncSession, table: str):
    """Hash on `session_id`, not range on `created_at`.

    Range-on-time was the obvious choice for an append-only log and is the
    wrong one here: every read is `WHERE session_id = ...` with no time
    predicate, so it would prune nothing.
    """
    strategy = await db_session.scalar(
        text("SELECT pg_get_partkeydef(c.oid) FROM pg_class c WHERE c.relname = :t"), {"t": table}
    )
    assert strategy == "HASH (session_id)"

    count = await db_session.scalar(
        text(
            "SELECT count(*) FROM pg_inherits i JOIN pg_class p ON p.oid = i.inhparent WHERE p.relname = :t"
        ),
        {"t": table},
    )
    assert count == EXPECTED_PARTITIONS


@pytest.mark.parametrize("table", ["events", "tool_outputs"])
async def test_primary_key_survived_partitioning(db_session: AsyncSession, table: str):
    """The second reason for hash-on-session, and the more important one.

    Postgres requires the partition key to be a subset of every unique
    constraint. `session_id` already is, so `(session_id, seq)` survives intact.
    Partitioning by `created_at` would have forced it to `(session_id, seq,
    created_at)` -- at which point the database no longer enforces that `seq`
    is unique per session, and `seq` is the SSE event id, the ordering
    guarantee and the fencing sequence all at once.
    """
    definition = await db_session.scalar(
        text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conrelid = CAST(:t AS regclass) AND contype = 'p'"
        ),
        {"t": table},
    )
    assert definition == "PRIMARY KEY (session_id, seq)"


async def test_duplicate_seq_for_one_session_is_still_rejected(db_session: AsyncSession):
    """The constraint above, exercised rather than merely inspected."""
    session_row = await _make_session(db_session)
    db_session.add(Event(session_id=session_row.id, seq=1, type="user_msg", payload=[{"type": "text", "text": "a"}]))
    await db_session.commit()

    db_session.add(Event(session_id=session_row.id, seq=1, type="user_msg", payload=[{"type": "text", "text": "b"}]))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_the_same_seq_in_a_different_session_is_fine(db_session: AsyncSession):
    """`seq` is monotonic *per session*, not globally -- which is what lets it
    be allocated by a per-session counter under a row lock rather than by a
    global sequence every worker would contend on."""
    first, second = await _make_session(db_session), await _make_session(db_session)
    db_session.add_all(
        [
            Event(session_id=first.id, seq=1, type="user_msg", payload=[]),
            Event(session_id=second.id, seq=1, type="user_msg", payload=[]),
        ]
    )
    await db_session.commit()  # must not raise


async def test_a_sessions_rows_all_live_in_one_partition(db_session: AsyncSession):
    """What makes the retention sweep's per-session delete cheap: it touches
    exactly one partition's index, never a scan across sixteen."""
    session_row = await _make_session(db_session)
    for seq in range(1, 6):
        db_session.add(Event(session_id=session_row.id, seq=seq, type="assistant_msg", payload=[]))
        db_session.add(ToolOutput(session_id=session_row.id, seq=seq, content="x"))
    await db_session.commit()

    partitions = await db_session.execute(
        text("SELECT DISTINCT tableoid::regclass::text FROM events WHERE session_id = :s"),
        {"s": session_row.id},
    )
    names = [row[0] for row in partitions]
    assert len(names) == 1, f"one session's events should not be spread across partitions: {names}"
    assert names[0].startswith("events_p")


async def test_a_session_scoped_read_prunes_to_a_single_partition(db_session: AsyncSession):
    """The performance property the key was chosen for. If someone switches to
    range partitioning, this is what breaks -- and nothing else would tell
    you."""
    session_row = await _make_session(db_session)
    # Without this the index assertion depends on table statistics: once
    # autovacuum has analyzed a partition holding a handful of rows, a seq
    # scan is genuinely cheaper and the planner rightly picks it. What this
    # test protects is that the primary key *can* serve the read, so take
    # the cheap-table shortcut off the table for this one EXPLAIN.
    await db_session.execute(text("SET LOCAL enable_seqscan = off"))
    plan = await db_session.execute(
        text(
            "EXPLAIN SELECT seq, type, payload FROM events "
            "WHERE session_id = :s AND seq > 3"
        ),
        {"s": session_row.id},
    )
    lines = [row[0] for row in plan]
    scanned = {line.split(" on ")[1].split()[0] for line in lines if " on events_p" in line}

    assert len(scanned) == 1, f"expected exactly one partition to be scanned, got {scanned}\n" + "\n".join(lines)
    assert any("Index" in line for line in lines), "the scan should ride the partition's primary key:\n" + "\n".join(lines)


async def test_writes_spread_across_partitions(db_session: AsyncSession):
    """Sanity check on the hash itself: many sessions should not all land in
    one partition, or the partitioning buys nothing."""
    sessions = [await _make_session(db_session) for _ in range(24)]
    for row in sessions:
        db_session.add(Event(session_id=row.id, seq=1, type="user_msg", payload=[]))
    await db_session.commit()

    used = await db_session.execute(
        text("SELECT count(DISTINCT tableoid) FROM events WHERE session_id = ANY(:ids)"),
        {"ids": [row.id for row in sessions]},
    )
    assert used.scalar_one() > 1
