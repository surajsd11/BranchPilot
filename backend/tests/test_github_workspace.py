"""Serving an ended session's Files tab from GitHub.

The bug: once a session finishes, its sandbox is torn down, every
`/files/*` proxy 409s, and the Files tab goes blank on exactly the
sessions a user comes back to review.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.clients.github_client import GithubBranchGone
from app.exceptions import PermissionDenied, SessionFilesGone, SessionNotActive
from app.services.github_workspace import GithubWorkspaceReader
from app.services.session_service import SessionService


def _repo():
    return SimpleNamespace(
        id=uuid.uuid4(),
        owner="acme",
        name="widgets",
        default_branch="main",
        github_repo_id=42,
        installation=SimpleNamespace(installation_id=7),
    )


def _session(repo, *, branch="feature/x", base="main"):
    return SimpleNamespace(id=uuid.uuid4(), repo_id=repo.id, branch_name=branch, base_branch=base)


def _reader(github):
    app = AsyncMock()
    app.mint_installation_token.return_value = "tok"
    return GithubWorkspaceReader(app, github), app


class TestReader:
    @pytest.mark.asyncio
    async def test_lists_files_from_the_sessions_own_branch(self):
        github = AsyncMock()
        github.get_tree.return_value = (["a.py", "b.py"], False)
        repo = _repo()
        reader, _ = _reader(github)

        files = await reader.list_files(_session(repo), repo)

        assert files == ["a.py", "b.py"]
        assert github.get_tree.await_args.args[3] == "feature/x"

    @pytest.mark.asyncio
    async def test_token_is_scoped_to_the_one_repo(self):
        """NFR-1: a leaked token's blast radius stays one repository."""
        github = AsyncMock()
        github.get_tree.return_value = ([], False)
        repo = _repo()
        reader, app = _reader(github)

        await reader.list_files(_session(repo), repo)

        assert app.mint_installation_token.await_args.kwargs["repository_ids"] == [42]

    @pytest.mark.asyncio
    async def test_truncated_tree_is_flagged_not_silently_short(self):
        github = AsyncMock()
        github.get_tree.return_value = (["a.py"], True)
        repo = _repo()
        reader, _ = _reader(github)

        files = await reader.list_files(_session(repo), repo)

        assert any("truncated" in entry for entry in files)

    @pytest.mark.asyncio
    async def test_original_is_read_at_the_base_branch(self):
        github = AsyncMock()
        github.get_file_content.return_value = "before"
        repo = _repo()
        reader, _ = _reader(github)

        await reader.file_original(_session(repo), repo, "a.py")

        assert github.get_file_content.await_args.args[-1] == "main"

    @pytest.mark.asyncio
    async def test_a_file_the_session_created_has_an_empty_original(self):
        """The diff view wants a blank left-hand side, not an error."""
        github = AsyncMock()
        github.get_file_content.side_effect = GithubBranchGone("no such file at base")
        repo = _repo()
        reader, _ = _reader(github)

        assert await reader.file_original(_session(repo), repo, "new.py") == ""

    @pytest.mark.asyncio
    async def test_file_diff_picks_out_the_one_file(self):
        github = AsyncMock()
        github.compare_patch.return_value = {"a.py": "@@ -1 +1 @@", "b.py": "@@ other @@"}
        repo = _repo()
        reader, _ = _reader(github)

        assert await reader.file_diff(_session(repo), repo, "a.py") == "@@ -1 +1 @@"

    @pytest.mark.asyncio
    async def test_unchanged_file_has_an_empty_diff(self):
        github = AsyncMock()
        github.compare_patch.return_value = {}
        repo = _repo()
        reader, _ = _reader(github)

        assert await reader.file_diff(_session(repo), repo, "a.py") == ""

    @pytest.mark.asyncio
    async def test_cumulative_diff_reassembles_git_style_headers(self):
        """GitHub returns hunks without a `diff --git` line; the frontend's
        existing renderer expects what `git diff` actually emits."""
        github = AsyncMock()
        github.compare_patch.return_value = {"b.py": "@@ b @@", "a.py": "@@ a @@"}
        repo = _repo()
        reader, _ = _reader(github)

        diff = await reader.cumulative_diff(_session(repo), repo)

        assert diff.startswith("diff --git a/a.py b/a.py")
        assert "diff --git a/b.py b/b.py" in diff

    @pytest.mark.asyncio
    async def test_falls_back_to_the_default_branch_for_older_rows(self):
        """Sessions created before branch_name was set at creation."""
        github = AsyncMock()
        github.get_tree.return_value = ([], False)
        repo = _repo()
        reader, _ = _reader(github)

        await reader.list_files(_session(repo, branch=None), repo)

        assert github.get_tree.await_args.args[3] == "main"


def _service(*, session, repo, agent_loop, github=None):
    sessions = AsyncMock()
    sessions.get.return_value = session
    repos = AsyncMock()
    repos.get.return_value = repo
    app = AsyncMock()
    app.mint_installation_token.return_value = "tok"
    return SessionService(
        db=AsyncMock(),
        session_repo=sessions,
        repo_repo=repos,
        event_repo=AsyncMock(),
        sandbox_orchestrator=AsyncMock(),
        agent_loop_client=agent_loop,
        github_app=app,
        github_client=github or AsyncMock(),
    )


class TestServiceFallback:
    @pytest.fixture
    def user(self):
        return SimpleNamespace(id=uuid.uuid4())

    @pytest.mark.asyncio
    async def test_a_live_sandbox_is_still_authoritative(self, user):
        """Never GitHub-first: a live session has uncommitted work in its
        sandbox that GitHub cannot see."""
        repo = _repo()
        session = _session(repo)
        session.user_id = user.id
        agent_loop = AsyncMock()
        agent_loop.list_files.return_value = ["from-sandbox.py"]
        github = AsyncMock()

        svc = _service(session=session, repo=repo, agent_loop=agent_loop, github=github)
        assert await svc.list_files(session.id, user) == ["from-sandbox.py"]
        github.get_tree.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_ended_session_falls_back_to_github(self, user):
        repo = _repo()
        session = _session(repo)
        session.user_id = user.id
        agent_loop = AsyncMock()
        agent_loop.list_files.side_effect = SessionNotActive("no owner")
        github = AsyncMock()
        github.get_tree.return_value = (["from-github.py"], False)

        svc = _service(session=session, repo=repo, agent_loop=agent_loop, github=github)
        assert await svc.list_files(session.id, user) == ["from-github.py"]

    @pytest.mark.asyncio
    async def test_every_file_read_falls_back_not_just_the_listing(self, user):
        repo = _repo()
        session = _session(repo)
        session.user_id = user.id
        agent_loop = AsyncMock()
        for method in ("read_file", "file_original", "file_diff", "cumulative_diff"):
            getattr(agent_loop, method).side_effect = SessionNotActive("no owner")
        github = AsyncMock()
        github.get_file_content.return_value = "contents"
        github.compare_patch.return_value = {"a.py": "@@ @@"}

        svc = _service(session=session, repo=repo, agent_loop=agent_loop, github=github)
        assert await svc.read_file(session.id, user, "a.py") == "contents"
        assert await svc.file_original(session.id, user, "a.py") == "contents"
        assert await svc.file_diff(session.id, user, "a.py") == "@@ @@"
        assert "diff --git" in await svc.cumulative_diff(session.id, user)

    @pytest.mark.asyncio
    async def test_a_deleted_branch_is_reported_as_permanently_gone(self, user):
        """GitHub auto-deletes head branches on merge for many repos, so
        this is a common outcome and needs its own explanation rather than
        a generic failure the UI would offer to retry."""
        repo = _repo()
        session = _session(repo)
        session.user_id = user.id
        agent_loop = AsyncMock()
        agent_loop.list_files.side_effect = SessionNotActive("no owner")
        github = AsyncMock()
        github.get_tree.side_effect = GithubBranchGone("404")

        svc = _service(session=session, repo=repo, agent_loop=agent_loop, github=github)
        with pytest.raises(SessionFilesGone) as caught:
            await svc.list_files(session.id, user)
        assert "deleted" in str(caught.value)

    @pytest.mark.asyncio
    async def test_a_disconnected_repo_is_reported_not_crashed(self, user):
        repo = _repo()
        session = _session(repo)
        session.user_id = user.id
        agent_loop = AsyncMock()
        agent_loop.list_files.side_effect = SessionNotActive("no owner")

        svc = _service(session=session, repo=None, agent_loop=agent_loop)
        with pytest.raises(SessionFilesGone):
            await svc.list_files(session.id, user)

    @pytest.mark.asyncio
    async def test_ownership_is_still_checked_before_any_github_call(self, user):
        """The fallback must not become a way to read another user's repo."""
        repo = _repo()
        session = _session(repo)
        session.user_id = uuid.uuid4()  # somebody else's
        github = AsyncMock()

        svc = _service(session=session, repo=repo, agent_loop=AsyncMock(), github=github)
        with pytest.raises(PermissionDenied):
            await svc.list_files(session.id, user)
        github.get_tree.assert_not_awaited()
