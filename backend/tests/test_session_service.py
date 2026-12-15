"""
`SessionService.forward_message` -- accepting a user message
(claude/NewArchitecture.md §5.1).

This file used to cover the typed *delivery* failures of the old push model:
look the owning Agent Loop instance up in Redis, HTTP-POST that machine, and
then handle `SessionNotActive` (fall back to resume), `HTTPError` (refuse and
ask the user to retry), and a stale routing key pointing at a dead process.

None of those failure modes exist any more, because nothing is delivered to
anybody. Backend appends to the durable log and marks the session `runnable`;
whichever worker polls next picks it up. What is left to test is the guard --
which states accept a message and which are refused.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.exceptions import PermissionDenied, SessionLimitReached, SessionNotAcceptingMessages
from app.services.session_service import SessionService


@pytest.fixture
def session_id() -> uuid.UUID:
    return uuid.uuid4()


@pytest.fixture
def user() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4())


@pytest.fixture
def service(user: SimpleNamespace, session_id: uuid.UUID):
    def build(
        *,
        status: str = "idle",
        owner_id=None,
        appended_seq: int | None = 7,
        plan_mode: bool = False,
    ):
        sessions = AsyncMock()
        sessions.get.return_value = SimpleNamespace(
            id=session_id,
            user_id=owner_id or user.id,
            pr_number=None,
            status=status,
            # Real `Session` rows always carry this (claude/plan-mode-plan.md);
            # it decides whether a message arriving at an *ended* session
            # starts a fresh plan cycle.
            plan_mode=plan_mode,
        )
        events = AsyncMock()
        events.append_user_message.return_value = appended_seq
        built = SessionService(
            db=AsyncMock(),
            session_repo=sessions,
            repo_repo=AsyncMock(),
            event_repo=events,
            sandbox_orchestrator=AsyncMock(),
            agent_loop_client=AsyncMock(),
            github_app=AsyncMock(),
            github_client=AsyncMock(),
        )
        return built, events

    return build


@pytest.mark.asyncio
async def test_forward_message_appends_to_the_log_and_finds_no_worker(
    service, session_id: uuid.UUID, user: SimpleNamespace
):
    """The whole method now. No owner lookup, no RPC, no retry ladder."""
    svc, events = service(status="idle")

    await svc.forward_message(session_id, user, "keep going")

    events.append_user_message.assert_awaited_once_with(session_id, "keep going")


@pytest.mark.asyncio
async def test_new_task_on_an_ended_session_resets_the_plan_gate(
    service, session_id: uuid.UUID, user: SimpleNamespace
):
    """A session that finished and is later given a *new* instruction must
    require its own plan approval.

    Without the reset the approval gate would apply only to a session's
    first task: the worker would rehydrate with `plan_phase = 'approved'`
    left over and hand the agent the full editor registry for work the
    user has never seen a plan for.
    """
    svc, _ = service(status="idle", plan_mode=True)

    await svc.forward_message(session_id, user, "now add tests")

    svc._sessions.start_new_plan_cycle.assert_awaited_once_with(session_id)


@pytest.mark.asyncio
async def test_a_cleanly_finished_session_can_be_picked_back_up(
    service, session_id: uuid.UUID, user: SimpleNamespace
):
    """`done` is a resting state, not a dead end.

    A session the agent finishes cleanly (message_user(DONE)) is released
    as `done`; one that merely comes to rest is `idle`. `done` was missing
    from every "accepts a message" list, so resume worked only on sessions
    that had petered out and silently 409'd on the ones that went well.
    """
    svc, events = service(status="done", plan_mode=True)

    await svc.forward_message(session_id, user, "now add tests")

    events.append_user_message.assert_awaited_once_with(session_id, "now add tests")
    svc._sessions.start_new_plan_cycle.assert_awaited_once_with(session_id)


@pytest.mark.asyncio
async def test_reply_to_a_blocked_session_keeps_the_same_plan(
    service, session_id: uuid.UUID, user: SimpleNamespace
):
    """`blocked` means a live turn is waiting on the human -- a plan
    approval, or an answer to a question. That is the same task, so the
    plan must survive it. This is the whole basis of the routing rule:
    `idle`/`failed` means a new task, anything else does not."""
    svc, _ = service(status="blocked", plan_mode=True)

    await svc.forward_message(session_id, user, "[plan-approved] go ahead")

    svc._sessions.start_new_plan_cycle.assert_not_awaited()


@pytest.mark.asyncio
async def test_plan_cycle_is_not_reset_when_plan_mode_is_off(
    service, session_id: uuid.UUID, user: SimpleNamespace
):
    svc, _ = service(status="idle", plan_mode=False)

    await svc.forward_message(session_id, user, "now add tests")

    svc._sessions.start_new_plan_cycle.assert_not_awaited()


@pytest.mark.asyncio
async def test_forward_message_refuses_when_the_append_is_rejected(
    service, session_id: uuid.UUID, user: SimpleNamespace
):
    """A `None` seq means the guarded append matched no row -- the session is
    `running` or `done`. Refusing beats silently accepting a message the
    running worker would never read, since it loaded its history at claim
    time."""
    svc, _ = service(status="running", appended_seq=None)

    with pytest.raises(SessionNotAcceptingMessages):
        await svc.forward_message(session_id, user, "stop!")


@pytest.mark.asyncio
async def test_forward_message_denies_someone_elses_session(
    service, session_id: uuid.UUID, user: SimpleNamespace
):
    svc, events = service(owner_id=uuid.uuid4())

    with pytest.raises(PermissionDenied):
        await svc.forward_message(session_id, user, "not mine")

    events.append_user_message.assert_not_awaited()


# ---------------------------------------------------------------------------
# The beta's lifetime session cap (Settings.max_sessions_per_user)
# ---------------------------------------------------------------------------


def _capped_service(existing: int, cap: int | None) -> SessionService:
    sessions = AsyncMock()
    sessions.count_for_user.return_value = existing
    kwargs = {} if cap is None else {"max_sessions_per_user": cap}
    return SessionService(
        db=AsyncMock(),
        session_repo=sessions,
        repo_repo=AsyncMock(),
        event_repo=AsyncMock(),
        sandbox_orchestrator=AsyncMock(),
        agent_loop_client=AsyncMock(),
        github_app=AsyncMock(),
        github_client=AsyncMock(),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_the_production_default_is_still_three():
    with pytest.raises(SessionLimitReached, match="3 sessions"):
        await _capped_service(existing=3, cap=None).create_session(SimpleNamespace(id=uuid.uuid4()), uuid.uuid4(), "x", "main", "b", True)


@pytest.mark.asyncio
async def test_a_raised_cap_is_what_gets_enforced():
    with pytest.raises(SessionLimitReached, match="50 sessions"):
        await _capped_service(existing=50, cap=50).create_session(SimpleNamespace(id=uuid.uuid4()), uuid.uuid4(), "x", "main", "b", True)


def test_the_setting_reaches_the_service(monkeypatch):
    """The wiring, not just the parameter: an env var that never reached the
    service would leave local testing stuck at 3 with no error anywhere."""
    import inspect

    from app import dependencies

    assert "max_sessions_per_user=settings.max_sessions_per_user" in inspect.getsource(dependencies.get_session_service)
    monkeypatch.setenv("MAX_SESSIONS_PER_USER", "50")
    from app.config import Settings

    assert Settings().max_sessions_per_user == 50
