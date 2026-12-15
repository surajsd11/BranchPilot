"""app/verification/verifier.py -- the independent verifier agent's core
loop, exercised via FakeLLMPort/FakeSandboxPort (tests/fakes.py) rather
than a real provider/sandbox. Covers the three outcomes
_run_verification_gate (loop/session_worker.py) actually branches on:
pass, fail, and "never concluded" (treated as fail)."""

import uuid

import pytest

from app.llm.port import Usage
from app.tools.base import ToolContext
from app.verification.verifier import _MAX_VERIFIER_TURNS, _reset_working_tree, run_verifier

from fakes import FakeLLMPort, FakeSandboxPort, text_turn, tool_turn


class _DummyEvents:
    async def publish(self, session_id, event: dict) -> None:
        pass


def _tool_context(sandbox: FakeSandboxPort) -> ToolContext:
    return ToolContext(
        session_id=uuid.uuid4(),
        sandbox=sandbox,
        events=_DummyEvents(),
        repo_id=uuid.uuid4(),
        repo_full_name="acme/widgets",
        repo_dir="/home/user/repo",
        default_branch="main",
        base_branch="main",
        secrets=None,
        github=None,
        record_pr_opened=lambda *a, **k: None,
    )


async def test_run_verifier_pass_after_running_tests():
    llm = FakeLLMPort(
        [
            tool_turn("run_test_suite", {"framework": "pytest", "command": "pytest"}),
            tool_turn(
                "report_verification_result",
                {"status": "pass", "tests_run": "pytest", "summary": "all tests pass", "evidence": "5 passed"},
            ),
        ]
    )
    sandbox = FakeSandboxPort()

    result = await run_verifier(llm, sandbox, _tool_context(sandbox), issue_text="fix the off-by-one bug")

    assert result.passed is True
    assert result.tests_run == "pytest"
    assert result.summary == "all tests pass"
    assert any("pytest" in cmd for cmd in sandbox.commands)


@pytest.mark.asyncio
async def test_run_verifier_reports_usage_for_each_completed_turn():
    llm = FakeLLMPort(
        [
            tool_turn("run_test_suite", {"framework": "pytest", "command": "pytest"}),
            tool_turn(
                "report_verification_result",
                {"status": "pass", "tests_run": "pytest", "summary": "all tests pass", "evidence": "5 passed"},
            ),
        ]
    )
    llm._turns[0].usage = Usage(prompt_tokens=100, completion_tokens=20)
    llm._turns[1].usage = Usage(prompt_tokens=50, completion_tokens=10)
    sandbox = FakeSandboxPort()
    reported: list[Usage | None] = []

    await run_verifier(
        llm,
        sandbox,
        _tool_context(sandbox),
        issue_text="fix the off-by-one bug",
        report_usage=lambda usage: _record_usage(reported, usage),
    )

    assert reported == [Usage(prompt_tokens=100, completion_tokens=20), Usage(prompt_tokens=50, completion_tokens=10)]


async def _record_usage(reported: list[Usage | None], usage: Usage | None) -> None:
    reported.append(usage)


async def test_run_verifier_fail_reports_evidence():
    llm = FakeLLMPort(
        [
            tool_turn(
                "report_verification_result",
                {"status": "fail", "tests_run": "pytest", "summary": "2 tests fail", "evidence": "FAILED test_x"},
            ),
        ]
    )
    sandbox = FakeSandboxPort()

    result = await run_verifier(llm, sandbox, _tool_context(sandbox), issue_text="fix the off-by-one bug")

    assert result.passed is False
    assert result.evidence == "FAILED test_x"


async def test_run_verifier_never_concludes_counts_as_fail():
    llm = FakeLLMPort([text_turn() for _ in range(_MAX_VERIFIER_TURNS)])
    sandbox = FakeSandboxPort()

    result = await run_verifier(llm, sandbox, _tool_context(sandbox), issue_text="fix the off-by-one bug")

    assert result.passed is False
    assert "did not conclude" in result.summary


async def test_reset_working_tree_uses_local_head_no_network():
    sandbox = FakeSandboxPort({"rev-parse HEAD": _outcome("abc123")})

    sha = await _reset_working_tree(sandbox, "/home/user/repo")

    assert sha == "abc123"
    assert any("rev-parse HEAD" in cmd for cmd in sandbox.commands)
    assert any("reset --hard abc123" in cmd for cmd in sandbox.commands)
    assert not any("fetch" in cmd or "origin" in cmd for cmd in sandbox.commands)


def _outcome(stdout: str):
    from app.sandbox.e2b_sandbox import CommandOutcome

    return CommandOutcome(stdout=stdout, stderr="", exit_code=0)


# ---------------------------------------------------------------------------
# Baseline-aware verification (claude/verification-baseline-plan.md).
#
# The scenario these encode is a real one: a correct change refused twice
# because the sandbox has no Postgres, so 33 tests error exactly as they
# error at the base commit.
# ---------------------------------------------------------------------------


async def test_fail_without_a_baseline_check_is_sent_back_with_the_baseline():
    """The safety net. A `fail` reached without consulting the baseline is
    precisely the refusal this feature exists to prevent, and it is
    expensive to get wrong -- the fixer burns an attempt, and after three
    the session parks for a human. So the verifier gets one more look."""
    llm = FakeLLMPort(
        [
            tool_turn(
                "report_verification_result",
                {"status": "fail", "tests_run": "pytest -q", "summary": "33 errors", "evidence": "db refused"},
                tool_use_id="tu_1",
            ),
            tool_turn(
                "report_verification_result",
                {
                    "status": "pass",
                    "tests_run": "pytest -q",
                    "summary": "those 33 errors are pre-existing",
                    "evidence": "same 33 at baseline",
                },
                tool_use_id="tu_2",
            ),
        ]
    )
    sandbox = FakeSandboxPort({"rev-parse HEAD": _outcome("fixsha")})

    result = await run_verifier(
        llm, sandbox, _tool_context(sandbox), issue_text="add usage tracking", base_commit="basesha"
    )

    assert result.passed is True
    assert result.baseline_checked is True
    # It was actually given the baseline to look at, not just asked again.
    sent = [
        block.get("text", "")
        for message in llm.calls[-1]
        for block in message["content"]
        if isinstance(block, dict)
    ]
    assert any("before any of the agent's changes" in text for text in sent)
    assert any("checkout --force --detach basesha" in cmd for cmd in sandbox.commands)


async def test_the_working_tree_comes_back_after_the_safety_net_baseline():
    llm = FakeLLMPort(
        [
            tool_turn(
                "report_verification_result",
                {"status": "fail", "tests_run": "pytest -q", "summary": "x", "evidence": "y"},
                tool_use_id="tu_1",
            ),
            tool_turn(
                "report_verification_result",
                {"status": "fail", "tests_run": "pytest -q", "summary": "genuinely new", "evidence": "y"},
                tool_use_id="tu_2",
            ),
        ]
    )
    sandbox = FakeSandboxPort({"rev-parse HEAD": _outcome("fixsha")})

    await run_verifier(
        llm, sandbox, _tool_context(sandbox), issue_text="fix it", base_commit="basesha"
    )

    checkouts = [c for c in sandbox.commands if "checkout --force --detach" in c]
    assert checkouts[-1].endswith("fixsha"), "the last checkout must return to the fixer's commit"


async def test_a_second_fail_with_the_baseline_in_hand_is_taken_at_its_word():
    """One extra round trip, not a loop until it says what we want."""
    llm = FakeLLMPort(
        [
            tool_turn(
                "report_verification_result",
                {"status": "fail", "tests_run": "pytest -q", "summary": "first", "evidence": "e"},
                tool_use_id="tu_1",
            ),
            tool_turn(
                "report_verification_result",
                {"status": "fail", "tests_run": "pytest -q", "summary": "still broken", "evidence": "e"},
                tool_use_id="tu_2",
            ),
        ]
    )
    sandbox = FakeSandboxPort({"rev-parse HEAD": _outcome("fixsha")})

    result = await run_verifier(
        llm, sandbox, _tool_context(sandbox), issue_text="fix it", base_commit="basesha"
    )

    assert result.passed is False
    assert result.summary == "still broken"


async def test_a_pass_verdict_is_never_second_guessed():
    llm = FakeLLMPort(
        [
            tool_turn(
                "report_verification_result",
                {"status": "pass", "tests_run": "pytest -q", "summary": "green", "evidence": "5 passed"},
            ),
        ]
    )
    sandbox = FakeSandboxPort()

    result = await run_verifier(
        llm, sandbox, _tool_context(sandbox), issue_text="fix it", base_commit="basesha"
    )

    assert result.passed is True
    assert not any("checkout --force --detach" in cmd for cmd in sandbox.commands)


async def test_fail_with_no_command_reported_cannot_be_rechecked():
    """Nothing to re-run at the baseline, so the verdict stands as given."""
    llm = FakeLLMPort(
        [
            tool_turn(
                "report_verification_result",
                {"status": "fail", "tests_run": "", "summary": "could not run tests", "evidence": ""},
            ),
        ]
    )
    sandbox = FakeSandboxPort({"rev-parse HEAD": _outcome("fixsha")})

    result = await run_verifier(
        llm, sandbox, _tool_context(sandbox), issue_text="fix it", base_commit="basesha"
    )

    assert result.passed is False
    assert result.baseline_checked is False


async def test_verifier_can_check_the_baseline_itself():
    """The intended path: the verifier notices failures and asks."""
    llm = FakeLLMPort(
        [
            tool_turn("check_baseline", {"command": "pytest -q"}, tool_use_id="tu_1"),
            tool_turn(
                "report_verification_result",
                {"status": "pass", "tests_run": "pytest -q", "summary": "pre-existing", "evidence": "e"},
                tool_use_id="tu_2",
            ),
        ]
    )
    sandbox = FakeSandboxPort({"rev-parse HEAD": _outcome("fixsha")})

    result = await run_verifier(
        llm, sandbox, _tool_context(sandbox), issue_text="fix it", base_commit="basesha"
    )

    assert result.baseline_checked is True
    assert result.passed is True


async def test_no_base_commit_leaves_the_verdict_unbaselined():
    """An unavailable baseline must not silently read as a clean one."""
    llm = FakeLLMPort(
        [
            tool_turn(
                "report_verification_result",
                {"status": "fail", "tests_run": "pytest -q", "summary": "broken", "evidence": "e"},
                tool_use_id="tu_1",
            ),
            tool_turn(
                "report_verification_result",
                {"status": "fail", "tests_run": "pytest -q", "summary": "broken", "evidence": "e"},
                tool_use_id="tu_2",
            ),
        ]
    )
    sandbox = FakeSandboxPort()

    result = await run_verifier(llm, sandbox, _tool_context(sandbox), issue_text="fix it")

    assert result.passed is False
    assert result.baseline_checked is False
