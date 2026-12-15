"""Models smoke test: the real relationship chain (User -> GithubInstallation
-> Repo -> Session -> Message -> ToolCall) round-trips through real,
migrated Postgres, and the one hand-written constraint
(`Message(session_id, sequence_no)` uniqueness) is actually enforced by
the schema Alembic produces -- not just declared in the model.
"""

import pytest
from cloudagent_core.db.models import (
    GithubInstallation,
    Message,
    Repo,
    Sandbox,
    Session,
    ToolCall,
    User,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession


async def test_full_relationship_chain_persists_and_reloads(db_session: AsyncSession):
    user = User(github_user_id=1, github_login="octocat")
    installation = GithubInstallation(
        user=user, installation_id=100, account_login="octocat", account_type="User"
    )
    repo = Repo(
        installation=installation,
        github_repo_id=200,
        owner="octocat",
        name="hello-world",
        default_branch="main",
        private=False,
    )
    session_row = Session(user=user, repo=repo, branch_name="agent/session-1", base_branch="main")
    message = Message(session=session_row, role="assistant", content=[{"type": "text", "text": "hi"}], sequence_no=0)
    tool_call = ToolCall(message=message, tool_name="shell_exec", tool_use_id="tu_1", input={"command": "ls"})
    sandbox = Sandbox(session=session_row, e2b_sandbox_id="e2b_abc")

    db_session.add_all([user, installation, repo, session_row, message, tool_call, sandbox])
    await db_session.commit()

    await db_session.refresh(session_row, attribute_names=["user", "repo", "messages", "sandboxes"])
    assert session_row.user.github_login == "octocat"
    assert session_row.repo.name == "hello-world"
    assert [m.id for m in session_row.messages] == [message.id]
    assert [s.id for s in session_row.sandboxes] == [sandbox.id]

    await db_session.refresh(message, attribute_names=["tool_calls"])
    assert [tc.id for tc in message.tool_calls] == [tool_call.id]


async def test_message_sequence_no_is_unique_per_session(db_session: AsyncSession):
    user = User(github_user_id=2, github_login="hubot")
    installation = GithubInstallation(user=user, installation_id=101, account_login="hubot", account_type="User")
    repo = Repo(
        installation=installation,
        github_repo_id=201,
        owner="hubot",
        name="repo",
        default_branch="main",
        private=False,
    )
    session_row = Session(user=user, repo=repo)
    db_session.add_all([user, installation, repo, session_row])
    await db_session.flush()

    db_session.add(Message(session=session_row, role="user", content=[], sequence_no=0))
    await db_session.flush()

    db_session.add(Message(session=session_row, role="user", content=[], sequence_no=0))
    with pytest.raises(IntegrityError):
        await db_session.flush()
