"""Construct a real SessionWorker.

This file exists because of a production `NameError`: a merge dropped
`from app.graph.builder import CodeIndexBuilder` from session_worker.py
while keeping `CodeIndexBuilder(...)` in `__init__`. Every session died on
rehydrate -- and the entire 181-test suite passed, because **nothing in it
ever ran `SessionWorker.__init__`**. The tests that touch the worker all
use `object.__new__(SessionWorker)` to skip the constructor's real
dependencies, which is reasonable for testing one method and useless for
catching this.

So these tests are deliberately shallow and deliberately about the
constructor itself. They do not assert behaviour; they assert that the
object can be built at all, which is the thing that was broken.
"""

import uuid

import pytest

from app.loop.session_worker import RepoContext, SessionWorker
from app.tools.registry import build_tool_registry

from fakes import FakeSandboxPort


class _Events:
    async def publish(self, session_id, event: dict) -> None:
        pass


def _repo_context() -> RepoContext:
    return RepoContext(
        repo_id=uuid.uuid4(),
        repo_full_name="acme/widgets",
        default_branch="main",
        installation_id=7,
        repo_github_id=42,
        base_branch="main",
        branch_name="feature/x",
    )


def _worker(**overrides) -> SessionWorker:
    kwargs = dict(
        session_id=uuid.uuid4(),
        session_factory=object(),
        worker_id="worker-1",
        epoch=1,
        llm=object(),
        tools=build_tool_registry(),
        events=_Events(),
        github_app=object(),
        repo_context=_repo_context(),
        sandbox=FakeSandboxPort(),
        installation_token="tok",
        e2b_api_key="key",
        e2b_template="base",
    )
    kwargs.update(overrides)
    return SessionWorker(**kwargs)


def test_a_worker_can_actually_be_constructed():
    """The regression test for the NameError. Nothing clever -- if a name
    used in `__init__` is not imported, this fails immediately, which is
    exactly what 181 other tests did not do."""
    assert _worker() is not None


def test_construction_builds_the_code_index():
    worker = _worker()
    assert worker._code_index is not None
    # Built, not started: indexing is kicked off later, from run(), so a
    # session that never asks a structural question pays nothing.
    assert worker._code_index_task is None


def test_construction_builds_a_usable_tool_context():
    """`_build_tool_context` runs inside `__init__`, so a field added to
    ToolContext without being passed here fails at construction too."""
    context = _worker()._tool_context
    assert context.sandbox is not None
    assert context.code_index is not None
    # The fixer never gets a baseline runner -- only the verifier's own
    # copy of the context does (app/verification/verifier.py).
    assert context.baseline is None


def test_plan_state_starts_gated_off_until_loaded_from_postgres():
    worker = _worker()
    assert worker._plan_mode is False
    assert worker._plan_phase == "researching"
    assert worker._plans == []


def test_usage_counters_start_at_zero():
    worker = _worker()
    assert worker._prompt_tokens == 0
    assert worker._completion_tokens == 0


def test_the_system_prompt_is_built_with_the_real_repo():
    worker = _worker()
    assert "acme/widgets" in worker._system_prompt


@pytest.mark.parametrize("branch_name", [None, "feature/x"])
def test_legacy_sessions_without_a_branch_name_still_construct(branch_name):
    """`RepoContext.branch_name` is nullable for rows written before
    branch-at-creation existed."""
    assert _worker(repo_context=RepoContext(
        repo_id=uuid.uuid4(),
        repo_full_name="acme/widgets",
        default_branch="main",
        installation_id=7,
        repo_github_id=42,
        base_branch="main",
        branch_name=branch_name,
    )) is not None
