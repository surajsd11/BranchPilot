"""`RepoRepository.sync_for_installation` against real Postgres
(claude/Bugs/DB_bugs.md #2): same reconciliation semantics as before, in a
constant number of statements instead of one or two per repo."""

import itertools

from cloudagent_core.db.models import GithubInstallation, Repo, Session, User
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.repo_repository import RepoRepository

_ids = itertools.count(700_000)


async def _installation(db: AsyncSession) -> GithubInstallation:
    n = next(_ids)
    user = User(github_user_id=n, github_login=f"user{n}")
    installation = GithubInstallation(user=user, installation_id=n, account_login=f"user{n}", account_type="User")
    db.add_all([user, installation])
    await db.flush()
    return installation


def _gh(repo_id: int, *, branch: str = "main", private: bool = False) -> dict:
    return {
        "id": repo_id,
        "owner": {"login": "acme"},
        "name": f"repo{repo_id}",
        "default_branch": branch,
        "private": private,
    }


async def _github_ids(db: AsyncSession, installation: GithubInstallation) -> set[int]:
    return set(await db.scalars(select(Repo.github_repo_id).where(Repo.installation_id == installation.id)))


async def test_first_sync_inserts_every_repo(db_session: AsyncSession):
    installation = await _installation(db_session)
    base = next(_ids)

    saved = await RepoRepository(db_session).sync_for_installation(installation, [_gh(base), _gh(base + 1)])

    assert {r.github_repo_id for r in saved} == {base, base + 1}
    assert await _github_ids(db_session, installation) == {base, base + 1}


async def test_resync_updates_in_place_and_rebinds_to_the_syncing_installation(db_session: AsyncSession):
    old = await _installation(db_session)
    new = await _installation(db_session)
    gid = next(_ids)
    repos = RepoRepository(db_session)
    [first] = await repos.sync_for_installation(old, [_gh(gid)])

    [second] = await repos.sync_for_installation(new, [_gh(gid, branch="trunk", private=True)])

    assert second.id == first.id, "same row, not a duplicate"
    assert second.default_branch == "trunk"
    assert second.private is True
    assert second.installation_id == new.id


async def test_vanished_repos_are_deleted_unless_a_session_still_references_them(db_session: AsyncSession):
    installation = await _installation(db_session)
    keep, orphan, referenced = next(_ids), next(_ids), next(_ids)
    repos = RepoRepository(db_session)
    saved = await repos.sync_for_installation(installation, [_gh(keep), _gh(orphan), _gh(referenced)])
    referenced_row = next(r for r in saved if r.github_repo_id == referenced)
    db_session.add(Session(user_id=installation.user_id, repo_id=referenced_row.id, base_branch="main"))
    await db_session.flush()

    await repos.sync_for_installation(installation, [_gh(keep)])

    assert await _github_ids(db_session, installation) == {keep, referenced}


async def test_an_empty_list_removes_everything_unreferenced(db_session: AsyncSession):
    installation = await _installation(db_session)
    repos = RepoRepository(db_session)
    await repos.sync_for_installation(installation, [_gh(next(_ids)), _gh(next(_ids))])

    assert await repos.sync_for_installation(installation, []) == []
    assert await _github_ids(db_session, installation) == set()


async def test_statement_count_does_not_grow_with_the_number_of_repos(db_session: AsyncSession):
    """The N+1 itself. 50 repos with 20 removed used to be ~70 sequential
    round trips."""
    installation = await _installation(db_session)
    repos = RepoRepository(db_session)
    ids = [next(_ids) for _ in range(50)]
    await repos.sync_for_installation(installation, [_gh(i) for i in ids])

    statements: list[str] = []
    sync_engine = db_session.bind.sync_engine if hasattr(db_session.bind, "sync_engine") else db_session.bind

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", count)
    try:
        await repos.sync_for_installation(installation, [_gh(i) for i in ids[:30]])
    finally:
        event.remove(sync_engine, "before_cursor_execute", count)

    assert 2 <= len(statements) <= 3, statements
    assert await _github_ids(db_session, installation) == set(ids[:30])
