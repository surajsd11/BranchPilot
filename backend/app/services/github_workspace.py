"""
Serving an ended session's Files tab from GitHub instead of its sandbox.

The problem: `/api/sessions/{id}/files/*` proxies to whichever Agent Loop
instance owns the session, which reads the real checkout inside the
sandbox. When a session finishes, ownership is released and the sandbox is
torn down -- so every one of those endpoints 409s and the Files tab goes
blank on exactly the sessions a user is most likely to come back and
review.

**GitHub is not a degraded substitute here.** Everything that survived a
finished session is, by definition, pushed: work that was uncommitted --
or committed but never pushed -- died with the sandbox regardless (a
documented v1 limit, see SessionWorker._recover_sandbox). So the pushed
branch is an *exact* view of what is left, not an approximation of it. The
UI should still say where the files came from, because a user who does not
know will read a missing edit as lost work rather than as work that never
made it out of the sandbox.

Tried second, never first: a *live* session has uncommitted work in its
sandbox that GitHub cannot see, so the sandbox stays authoritative for as
long as there is one.
"""

from __future__ import annotations

import logging

from cloudagent_core.db.models import Repo, Session
from cloudagent_core.github_app import GithubApp

from app.clients.github_client import GithubBranchGone, GithubClient

logger = logging.getLogger(__name__)

_TRUNCATION_NOTICE = (
    "... [file list truncated by GitHub -- this repository is too large to list in one request] ..."
)


class GithubWorkspaceReader:
    """The five workspace reads, backed by the GitHub API.

    Mirrors `AgentLoopClient`'s file surface exactly so `SessionService`
    can fall through from one to the other without either side knowing
    about the other's existence.
    """

    def __init__(self, github_app: GithubApp, github: GithubClient) -> None:
        self._github_app = github_app
        self._github = github

    async def _token(self, repo: Repo) -> str:
        # Scoped to this one repo, same as every other token this codebase
        # mints (NFR-1) -- a leaked token's blast radius stays one repo.
        return await self._github_app.mint_installation_token(
            repo.installation.installation_id, repository_ids=[repo.github_repo_id]
        )

    @staticmethod
    def _refs(session: Session, repo: Repo) -> tuple[str, str]:
        """(head, base) for this session.

        `branch_name` is set at session creation, before the agent starts
        (claude/session-resume-plan.md), so it is reliable here even for a
        session that never opened a PR. Falling back to the repo default
        keeps this working for older rows written before that change.
        """
        head = session.branch_name or repo.default_branch
        base = session.base_branch or repo.default_branch
        return head, base

    async def list_files(self, session: Session, repo: Repo) -> list[str]:
        head, _ = self._refs(session, repo)
        paths, truncated = await self._github.get_tree(await self._token(repo), repo.owner, repo.name, head)
        if truncated:
            # Appended rather than raised: a partial tree is still useful,
            # and the user needs to know it is partial. Silently short is
            # the one outcome that would mislead.
            paths = [*paths, _TRUNCATION_NOTICE]
        return paths

    async def read_file(self, session: Session, repo: Repo, path: str) -> str:
        head, _ = self._refs(session, repo)
        return await self._github.get_file_content(await self._token(repo), repo.owner, repo.name, path, head)

    async def file_original(self, session: Session, repo: Repo, path: str) -> str:
        """The file as it was before this session -- read at the *base*
        branch, which is what the sandbox-backed version means by
        "original" too."""
        _, base = self._refs(session, repo)
        try:
            return await self._github.get_file_content(await self._token(repo), repo.owner, repo.name, path, base)
        except GithubBranchGone:
            # A file the session created has no "original", and the diff
            # view wants an empty left-hand side, not an error.
            return ""

    async def file_diff(self, session: Session, repo: Repo, path: str) -> str:
        head, base = self._refs(session, repo)
        patches = await self._github.compare_patch(await self._token(repo), repo.owner, repo.name, base, head)
        return patches.get(path, "")

    async def cumulative_diff(self, session: Session, repo: Repo) -> str:
        head, base = self._refs(session, repo)
        patches = await self._github.compare_patch(await self._token(repo), repo.owner, repo.name, base, head)
        # Reassembled with a `diff --git` header per file so the frontend's
        # existing unified-diff rendering (DiffLines.tsx) sees the same
        # shape `git diff` produces in the sandbox -- GitHub returns each
        # file's hunks without one.
        return "\n".join(
            f"diff --git a/{path} b/{path}\n{patch}" for path, patch in sorted(patches.items()) if patch
        )
