"""Data access for `repos`. See services/github_service.py (populating
this list) and services/session_service.py (reading from it when a
session is created)."""

import uuid

from cloudagent_core.db.models import GithubInstallation, Repo
from cloudagent_core.db.models import Session as SessionModel
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload


class RepoRepository:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get(self, repo_id: uuid.UUID) -> Repo | None:
        # `selectinload` eager-loads `repo.installation` in the same
        # round trip, rather than lazily querying for it the first time
        # something accesses `.installation` -- SessionService needs that
        # relationship immediately (to check `repo.installation.user_id`),
        # and lazy-loading isn't even possible after this async session
        # closes, so eager-loading here isn't just an optimization, it's
        # required.
        result = await self._db.execute(
            select(Repo).where(Repo.id == repo_id).options(selectinload(Repo.installation))
        )
        return result.scalar_one_or_none()

    async def list_for_installation(self, installation_id: uuid.UUID) -> list[Repo]:
        result = await self._db.execute(select(Repo).where(Repo.installation_id == installation_id))
        return list(result.scalars())

    async def list_for_user(self, user_id: uuid.UUID) -> list[Repo]:
        """Every repo across every installation this user owns -- what
        the "pick a repo to start a session against" screen needs (FR-4).
        A join rather than N+1 separate `list_for_installation` calls."""
        result = await self._db.execute(
            select(Repo).join(GithubInstallation).where(GithubInstallation.user_id == user_id)
        )
        return list(result.scalars())

    async def sync_for_installation(self, installation: GithubInstallation, repos: list[dict]) -> list[Repo]:
        """Reconciles our local `repos` rows for this installation against
        GitHub's current list: upsert everything present, and remove
        anything we have locally that GitHub no longer returns (repo
        deleted, or access revoked without a full App uninstall). `repos`
        must be the *complete* current list for this installation, not a
        partial page, or the removal side below would wrongly delete
        repos that just weren't in this particular slice.

        This is what actually closes the staleness gap -- GithubService
        calls this both on first connect and on every threshold-triggered
        resync (see GithubService.list_repos_for_user).

        Two round trips plus one delete however many repos there are -- it
        used to be one SELECT per repo plus one COUNT per removed repo, all
        sequential, on the path the repo picker waits on (claude/Bugs/
        DB_bugs.md #2). The upsert is also the only shape that is safe when
        two syncs overlap (a webhook-triggered one and a user-triggered one):
        a read-then-insert lets both read "absent" and the second INSERT then
        dies on the unique index.
        """
        saved: list[Repo] = []
        if repos:
            upsert = insert(Repo).values(
                [
                    {
                        "installation_id": installation.id,
                        "github_repo_id": repo_data["id"],
                        "owner": repo_data["owner"]["login"],
                        "name": repo_data["name"],
                        "default_branch": repo_data["default_branch"],
                        "private": repo_data["private"],
                    }
                    for repo_data in repos
                ]
            )
            upsert = upsert.on_conflict_do_update(
                index_elements=[Repo.github_repo_id],
                set_={
                    "default_branch": upsert.excluded.default_branch,
                    "private": upsert.excluded.private,
                    # A repo can migrate to a different installation -- most
                    # commonly a reinstall, which always gets a brand-new
                    # installation_id (see GithubService.list_repos_for_user's
                    # 404-skip comment). Without this, a repo whose original
                    # installation later goes dead keeps pointing at it
                    # forever, even after a live installation successfully
                    # re-synced it -- and a session-create against it would
                    # then 404 minting a token, despite the repo picker showing
                    # it as available.
                    "installation_id": upsert.excluded.installation_id,
                },
            )
            result = await self._db.scalars(
                upsert.returning(Repo), execution_options={"populate_existing": True}
            )
            saved = list(result)

        # GitHub no longer reports these for the installation. Only
        # hard-delete the ones nothing references -- a `Session` row's
        # `repo_id` foreign key would otherwise fail. A repo with existing
        # sessions is left in place; SessionService.create_session's own
        # error handling is what catches "this repo isn't actually accessible
        # anymore" at the point it'd matter for that leftover row.
        fresh_github_ids = [repo_data["id"] for repo_data in repos]
        stale_ids = list(
            await self._db.scalars(
                select(Repo.id).where(
                    Repo.installation_id == installation.id, Repo.github_repo_id.not_in(fresh_github_ids)
                )
            )
        )
        if stale_ids:
            referenced = select(SessionModel.repo_id).where(SessionModel.repo_id.in_(stale_ids))
            await self._db.execute(delete(Repo).where(Repo.id.in_(stale_ids), Repo.id.not_in(referenced)))

        await self._db.flush()
        return saved
