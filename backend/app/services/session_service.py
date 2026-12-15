"""
SessionService: the orchestrator for the busiest flow in this service --
creating a session, and forwarding follow-up messages into one that's
already running. See flows 03 and 04 in .Arch/backend-class-map.html for
the exact call sequence this class implements; this file is that
sequence made real.

This class is a Facade: `create_session()` hides a five-step recipe
(check access, mint a token, persist the row, provision a sandbox, hand
off to Agent Loop) behind one method, so the router doesn't need to know
that recipe exists at all.
"""

import uuid

import httpx
from cloudagent_core.db.models import Session, User
from cloudagent_core.github_app import GithubApp
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.agent_loop_client import AgentLoopClient
from app.clients.github_client import GithubBranchGone, GithubClient
from app.exceptions import (
    AgentLoopUnavailable,
    PermissionDenied,
    RepoNotAccessible,
    SessionLimitReached,
    SessionNotAcceptingMessages,
    SessionFilesGone,
    SessionNotActive,
    SessionPrAlreadyMerged,
)
from app.repositories.repo_repository import RepoRepository
from app.repositories.event_repository import EventRepository
from app.repositories.session_repository import SessionRepository
from app.services.github_workspace import GithubWorkspaceReader
from app.services.sandbox_orchestrator import SandboxOrchestrator


class SessionService:
    def __init__(
        self,
        db: AsyncSession,
        session_repo: SessionRepository,
        repo_repo: RepoRepository,
        event_repo: EventRepository,
        sandbox_orchestrator: SandboxOrchestrator,
        agent_loop_client: AgentLoopClient,
        github_app: GithubApp,
        github_client: GithubClient,
        *,
        # Lifetime cap for this beta, not a concurrency limit -- see
        # exceptions.SessionLimitReached. Settings.max_sessions_per_user:
        # 3 in production, raised locally for testing.
        max_sessions_per_user: int = 3,
    ) -> None:
        # Held directly (not just via the repositories) for one reason:
        # `create_session` needs to commit mid-request, not just at the
        # end -- see the comment at the call site for why.
        self._db = db
        self._sessions = session_repo
        self._repos = repo_repo
        self._events = event_repo
        self._sandboxes = sandbox_orchestrator
        self._agent_loop = agent_loop_client
        self._github_app = github_app
        self._github = github_client
        self._max_sessions_per_user = max_sessions_per_user

    async def create_session(
        self,
        user: User,
        repo_id: uuid.UUID,
        initial_message: str,
        base_branch: str,
        branch_name: str,
        plan_mode: bool = True,
    ) -> Session:
        # Beta cap: N sessions total per user, lifetime, any status (cost
        # containment -- see exceptions.SessionLimitReached). Checked
        # first, before anything that touches GitHub or provisions a
        # sandbox, so a user already at the cap fails fast without
        # spending either.
        if await self._sessions.count_for_user(user.id) >= self._max_sessions_per_user:
            raise SessionLimitReached(
                f"This beta caps each account at {self._max_sessions_per_user} sessions total. "
                "You've used all of yours."
            )

        repo = await self._repos.get(repo_id)
        # Same exception, same eventual HTTP response, whether `repo_id`
        # doesn't exist at all or belongs to someone else's installation
        # -- see app/exceptions.py for why that ambiguity is intentional.
        if repo is None or repo.installation.user_id != user.id:
            raise PermissionDenied(f"repo {repo_id} not accessible to user {user.id}")

        # Scoped to exactly this one repo (via repository_ids) so a
        # leaked token's blast radius is one repo, not everything the
        # installation can see. ~1hr TTL, in-memory only from here on --
        # see Requirements/requirements.md NFR-1.
        #
        # This is also the point where a *stale* repo row gets caught,
        # not just a missing/foreign one: our local row can outlive
        # GitHub's actual grant for up to the repo-list staleness window
        # (GithubService._REPO_SYNC_THRESHOLD), or the row may have been
        # deliberately left in place by RepoRepository.sync_for_installation
        # because it still has sessions against it. Either way, GitHub
        # itself will refuse to mint a token scoped to a repo_id it no
        # longer grants access to -- that surfaces as an HTTPStatusError
        # here, which we turn into a clear, typed failure instead of a
        # raw 500 from an unhandled exception deep in an httpx call.
        try:
            installation_token = await self._github_app.mint_installation_token(
                repo.installation.installation_id, repository_ids=[repo.github_repo_id]
            )
        except httpx.HTTPStatusError as exc:
            raise RepoNotAccessible(
                f"{repo.owner}/{repo.name} is no longer accessible via this GitHub App installation -- "
                "it may have been removed or access revoked. Reconnect the repo and try again."
            ) from exc

        session = await self._sessions.create(
            user_id=user.id,
            repo_id=repo_id,
            initial_message=initial_message,
            base_branch=base_branch,
            branch_name=branch_name,
            plan_mode=plan_mode,
        )
        sandbox = await self._sandboxes.provision(session.id)

        # Commit here, before calling out to Agent Loop -- not just at
        # the end of the request the way every other flow in this
        # service works. Agent Loop reads this session directly from its
        # own, separate DB connection (a different process entirely) the
        # moment `/start` is called below; under Postgres's default
        # read-committed isolation, that connection genuinely cannot see
        # this row until this transaction commits. Without this, `/start`
        # deterministically 404s on a session that (from backend's own
        # perspective) very much exists -- not a race that sometimes
        # loses, an ordering bug that always loses.
        await self._db.commit()

        # From this point on, Agent Loop drives the session -- but backend no
        # longer *hands it over*. There is no `/start` call to a chosen
        # instance, and therefore no hand-off that can fail: the initial
        # message is appended to the durable log and the session is marked
        # `runnable`, and whichever worker polls next claims it
        # (claude/NewArchitecture.md §5.1). The whole
        # provision-then-call-then-clean-up-on-HTTPError dance this replaced
        # existed only because the old design had to reach a specific process.
        seq = await self._events.append_user_message(session.id, initial_message)
        if seq is None:
            # Must never happen -- we created this row moments ago, so its
            # status is whatever `create` set. Checked anyway because the
            # failure mode is invisible: the session would sit in its initial
            # state forever with an empty log, no worker would ever claim it,
            # and the SSE stream would emit keepalives and nothing else. That
            # is precisely how this was found the first time.
            raise AgentLoopUnavailable(
                f"session {session.id} was created but its first message could not be queued "
                f"(status={session.status!r}); the session cannot start"
            )
        await self._db.commit()

        return session

    async def forward_message(self, session_id: uuid.UUID, user: User, text: str) -> None:
        """Accept a user message. Two writes, then done.

        This used to be the most complicated method in the service: look up
        which Agent Loop instance owned the session in Redis, HTTP-POST that
        specific machine, and then handle every way that can go wrong --
        `SessionNotActive` meant fall back to `resume_session`, an `HTTPError`
        meant refuse and ask the user to retry, and a stale routing key meant
        delivering to a process that had already died.

        None of that exists now (claude/NewArchitecture.md §5.1). The message
        goes into the durable log and the session is marked `runnable`; some
        worker's claim poll picks it up. *Which* worker is nobody's business,
        and there is no delivery to fail.

        The append is guarded rather than unconditional: `running` and `done`
        are refused, because we deliberately do not support mid-turn
        interjection (§6.5). A message appended while a worker is mid-turn
        would be silently swallowed -- the worker loaded its history when it
        claimed the session -- and a visible 409 beats a message that vanishes.
        """
        session = await self._sessions.get(session_id)
        if session is None or session.user_id != user.id:
            raise PermissionDenied(f"session {session_id} not accessible to user {user.id}")

        # A merged PR is a dead end: GitHub has no "reopen and add commits" for
        # an already-merged PR, so there is nothing meaningful to continue.
        await self._refuse_if_pr_merged(session)

        # Captured before the append flips the row to `runnable` -- this is
        # the signal that tells "a reply to a live session" apart from "a new
        # task on a session that had ended", and it is the *only* thing that
        # distinguishes them. No heuristic and no LLM judgment needed: a
        # session only reaches `done`/`idle`/`failed` by having genuinely
        # finished (message_user(DONE)), come to rest, or terminally failed --
        # all of which close out whatever task was in flight. `done` in
        # particular is the *cleanest* finish, so leaving it out (as an earlier
        # version did) meant the approval gate silently skipped exactly the
        # sessions that had completed properly.
        was_ended = session.status in ("idle", "failed", "done")

        seq = await self._events.append_user_message(session_id, text)
        if seq is None:
            raise SessionNotAcceptingMessages(
                f"session {session_id} is '{session.status}' and cannot accept a message right now"
            )

        if was_ended and session.plan_mode:
            await self._sessions.start_new_plan_cycle(session_id)

    async def _refuse_if_pr_merged(self, session: Session) -> None:
        """A merged PR is a dead end for resume: GitHub has no "reopen and
        add commits" for a PR that's already merged (unlike one that's
        simply closed) -- see the GithubClient.get_pull_request docstring.
        Only relevant once a PR actually exists; a session that never got
        that far has nothing to check."""
        if session.pr_number is None:
            return
        repo = await self._repos.get(session.repo_id)
        if repo is None:
            return  # repo itself is gone -- resume_session's own handling surfaces a clearer error than this check could
        installation_token = await self._github_app.mint_installation_token(
            repo.installation.installation_id, repository_ids=[repo.github_repo_id]
        )
        pr = await self._github.get_pull_request(installation_token, repo.owner, repo.name, session.pr_number)
        if pr.get("merged"):
            raise SessionPrAlreadyMerged(
                f"session {session.id}'s PR (#{session.pr_number}) was already merged -- start a new session instead"
            )

    async def list_sessions(self, user: User) -> list[Session]:
        return await self._sessions.list_for_user(user.id)

    async def get_session(self, session_id: uuid.UUID, user: User) -> Session:
        session = await self._sessions.get(session_id)
        if session is None or session.user_id != user.id:
            raise PermissionDenied(f"session {session_id} not accessible to user {user.id}")
        return session

    async def get_messages(self, session_id: uuid.UUID, user: User) -> list:
        # Ownership check first, same as every other per-session read --
        # a user can't page through another user's session history just
        # by guessing/enumerating a UUID.
        await self.get_session(session_id, user)
        # Reads the event log, not `messages` -- see
        # `EventRepository.list_messages` for why the projection differs from
        # the one agent_loop uses to rebuild LLM history from the same rows.
        return await self._events.list_messages(session_id)

    # ------------------------------------------------------------------
    # Live workspace view (claude/live-workspace-view-plan.md §2/§3) --
    # thin pull-only proxies to whichever Agent Loop instance owns the
    # session, same ownership check as every other per-session read
    # above. `AgentLoopClient` raises `SessionNotActive` (-> 409) if
    # there's no live owner to ask right now.
    # ------------------------------------------------------------------

    async def list_files(self, session_id: uuid.UUID, user: User) -> list[str]:
        session = await self.get_session(session_id, user)
        try:
            return await self._agent_loop.list_files(session_id)
        except SessionNotActive:
            return await self._from_github(session, lambda reader, repo: reader.list_files(session, repo))

    async def read_file(self, session_id: uuid.UUID, user: User, path: str) -> str:
        session = await self.get_session(session_id, user)
        try:
            return await self._agent_loop.read_file(session_id, path)
        except SessionNotActive:
            return await self._from_github(session, lambda reader, repo: reader.read_file(session, repo, path))

    async def file_original(self, session_id: uuid.UUID, user: User, path: str) -> str:
        session = await self.get_session(session_id, user)
        try:
            return await self._agent_loop.file_original(session_id, path)
        except SessionNotActive:
            return await self._from_github(session, lambda reader, repo: reader.file_original(session, repo, path))

    async def file_diff(self, session_id: uuid.UUID, user: User, path: str) -> str:
        session = await self.get_session(session_id, user)
        try:
            return await self._agent_loop.file_diff(session_id, path)
        except SessionNotActive:
            return await self._from_github(session, lambda reader, repo: reader.file_diff(session, repo, path))

    async def cumulative_diff(self, session_id: uuid.UUID, user: User) -> str:
        session = await self.get_session(session_id, user)
        try:
            return await self._agent_loop.cumulative_diff(session_id)
        except SessionNotActive:
            return await self._from_github(session, lambda reader, repo: reader.cumulative_diff(session, repo))

    async def _from_github(self, session: Session, read):
        """Fallback for a session with no live sandbox to ask.

        Sandbox first, GitHub second, never the other way round: a *live*
        session has uncommitted work in its sandbox that GitHub cannot see,
        so the sandbox stays authoritative for as long as one exists. Once
        it is gone, the pushed branch is an exact view of what survived
        (anything uncommitted died with the sandbox either way) -- see
        services/github_workspace.py.
        """
        repo = await self._repos.get(session.repo_id)
        if repo is None:
            raise SessionFilesGone(f"session {session.id}'s repository is no longer connected")
        reader = GithubWorkspaceReader(self._github_app, self._github)
        try:
            return await read(reader, repo)
        except GithubBranchGone as exc:
            raise SessionFilesGone(
                f"this session's branch is no longer on GitHub -- it was most likely deleted "
                f"automatically after its pull request merged ({exc})"
            ) from exc
