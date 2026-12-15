"""Repos whose test suite cannot run in the sandbox at all, and the commands
that broke getting a PR open (claude/Bugs/bug.md #13, #14).

The scenario these encode: a repo needing a GPU / model weights / paid API
keys. Before this, the verifier could only say pass or fail, "pass" required
a real test run, so every attempt failed, and after three the session parked
for a human -- a correct change that could never become a PR.
"""

import uuid

from app.loop import session_worker
from app.loop.session_worker import SessionWorker
from app.sandbox.e2b_sandbox import CommandOutcome, E2BSandbox
from app.tools.base import ToolContext, ToolResult
from app.tools.git_github import GitCreatePrTool
from app.tools.test_runner import RunTestSuiteTool
from app.verification.verifier import VerificationResult, run_verifier

from fakes import FakeLLMPort, FakeSandboxPort, tool_turn

_UNRUNNABLE = {
    "status": "unverifiable",
    "tests_run": "pytest -q",
    "blocker": "needs a CUDA GPU: torch.cuda.is_available() is False",
    "summary": "compiled the changed modules, ran the CPU-only unit subset (12 passed)",
    "evidence": "RuntimeError: No CUDA GPUs are available",
}


class _DummyEvents:
    async def publish(self, session_id, event: dict) -> None:
        pass


def _tool_context(sandbox) -> ToolContext:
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
        record_pr_opened=_record_pr_opened,
    )


async def _record_pr_opened(*args, **kwargs) -> None:
    pass


def _outcome(stdout: str = "", exit_code: int = 0, stderr: str = "") -> CommandOutcome:
    return CommandOutcome(stdout=stdout, stderr=stderr, exit_code=exit_code)


# -- the verifier -------------------------------------------------------------


async def test_unverifiable_stands_when_the_baseline_cannot_run_it_either():
    llm = FakeLLMPort([tool_turn("report_verification_result", _UNRUNNABLE)])
    sandbox = FakeSandboxPort(
        {"rev-parse HEAD": _outcome("fixsha"), "pytest -q": _outcome(exit_code=1, stderr="No CUDA GPUs")}
    )

    result = await run_verifier(llm, sandbox, _tool_context(sandbox), issue_text="fix it", base_commit="basesha")

    assert result.passed is False
    assert result.unverifiable is True
    assert "CUDA" in result.blocker
    assert result.baseline_checked is True
    assert any("checkout --force --detach basesha" in cmd for cmd in sandbox.commands)


async def test_unverifiable_is_rejected_when_the_command_passes_at_the_baseline():
    """The guard that stops 'unverifiable' being an escape hatch: the claim
    is checked, not taken on the model's word."""
    llm = FakeLLMPort(
        [
            tool_turn("report_verification_result", _UNRUNNABLE, tool_use_id="tu_1"),
            tool_turn(
                "report_verification_result",
                {"status": "fail", "tests_run": "pytest -q", "summary": "new failure", "evidence": "e"},
                tool_use_id="tu_2",
            ),
        ]
    )
    # Green at the baseline: the sandbox *can* run it.
    sandbox = FakeSandboxPort({"rev-parse HEAD": _outcome("fixsha"), "pytest -q": _outcome(exit_code=0)})

    result = await run_verifier(llm, sandbox, _tool_context(sandbox), issue_text="fix it", base_commit="basesha")

    assert result.unverifiable is False
    assert result.passed is False
    sent = [b.get("text", "") for m in llm.calls[-1] for b in m["content"] if isinstance(b, dict)]
    assert any("not unverifiable" in text for text in sent)


async def test_unverifiable_twice_after_rejection_is_a_fail_not_a_pass():
    llm = FakeLLMPort(
        [
            tool_turn("report_verification_result", _UNRUNNABLE, tool_use_id="tu_1"),
            tool_turn("report_verification_result", _UNRUNNABLE, tool_use_id="tu_2"),
        ]
    )
    sandbox = FakeSandboxPort({"rev-parse HEAD": _outcome("fixsha"), "pytest -q": _outcome(exit_code=0)})

    result = await run_verifier(llm, sandbox, _tool_context(sandbox), issue_text="fix it", base_commit="basesha")

    assert result.passed is False
    assert result.unverifiable is False
    assert "rejected" in result.summary


async def test_unverifiable_without_a_blocker_is_sent_back():
    llm = FakeLLMPort(
        [
            tool_turn("report_verification_result", {**_UNRUNNABLE, "blocker": ""}, tool_use_id="tu_1"),
            tool_turn("report_verification_result", _UNRUNNABLE, tool_use_id="tu_2"),
        ]
    )
    sandbox = FakeSandboxPort({"rev-parse HEAD": _outcome("fixsha"), "pytest -q": _outcome(exit_code=1)})

    result = await run_verifier(llm, sandbox, _tool_context(sandbox), issue_text="fix it", base_commit="basesha")

    assert result.unverifiable is True
    assert len(llm.calls) == 2


async def test_unverifiable_with_no_base_commit_still_stands():
    """No baseline to test the claim against -- consistent with it, not
    evidence against it."""
    llm = FakeLLMPort([tool_turn("report_verification_result", _UNRUNNABLE)])
    sandbox = FakeSandboxPort({"rev-parse HEAD": _outcome("fixsha")})

    result = await run_verifier(llm, sandbox, _tool_context(sandbox), issue_text="fix it")

    assert result.unverifiable is True
    assert result.baseline_checked is False


# -- the gate -----------------------------------------------------------------


async def test_the_gate_opens_an_unverifiable_fix_as_a_labelled_draft(monkeypatch):
    async def fake_verifier(*args, **kwargs):
        return VerificationResult(
            passed=False,
            summary="compiled the changed modules",
            tests_run="pytest -q",
            evidence="No CUDA GPUs",
            unverifiable=True,
            blocker="needs a CUDA GPU",
        )

    opened: list[dict] = []

    async def fake_create_pr(self, tool_use_id, input, context):
        opened.append(input)
        return ToolResult(tool_use_id=tool_use_id, content="opened pull request: https://github.com/a/b/pull/7")

    monkeypatch.setattr(session_worker, "run_verifier", fake_verifier)
    monkeypatch.setattr(GitCreatePrTool, "execute", fake_create_pr)

    worker = SessionWorker.__new__(SessionWorker)
    worker._verification_attempts = 2
    worker._verification_max_attempts = 3
    worker._history = [{"role": "user", "content": [{"type": "text", "text": "speed up inference"}]}]
    worker._llm = worker._sandbox = worker._tool_context = None

    async def no_base_commit():
        return None

    async def no_usage(usage):
        pass

    worker._load_base_commit = no_base_commit
    worker._report_usage = no_usage

    result = await worker._run_verification_gate("tu_1", {"title": "t", "body": "what changed"})

    assert opened, "an unrunnable suite must not block the PR"
    assert opened[0]["draft"] is True
    assert "unverified" in opened[0]["body"]
    assert "needs a CUDA GPU" in opened[0]["body"]
    assert result.is_error is False
    assert result.blocked is False
    assert "DRAFT" in result.content
    assert worker._verification_attempts == 0


# -- the commands -------------------------------------------------------------


class _RecordingSandbox(FakeSandboxPort):
    def __init__(self, outcomes=None) -> None:
        super().__init__(outcomes)
        self.cwds: list[str | None] = []

    async def run_command(self, cmd, *, cwd=None, timeout=120, **kwargs):
        self.cwds.append(cwd)
        return await super().run_command(cmd, cwd=cwd, timeout=timeout, **kwargs)

    async def write_file(self, path, content):
        pass


async def test_git_create_pr_never_relies_on_the_inherited_cwd():
    """bug.md #13: a stale inherited cwd killed the command at process start,
    before an in-command `cd` could ever run."""
    sandbox = _RecordingSandbox({"gh pr create": _outcome("https://github.com/acme/widgets/pull/3\n")})

    await GitCreatePrTool().execute("tu_1", {"title": "t", "body": "b", "draft": True}, _tool_context(sandbox))

    assert sandbox.cwds and all(cwd == "/home/user/repo" for cwd in sandbox.cwds)
    assert any("--draft" in cmd for cmd in sandbox.commands)


async def test_git_create_pr_is_not_a_draft_by_default():
    sandbox = _RecordingSandbox({"gh pr create": _outcome("https://github.com/acme/widgets/pull/3\n")})

    await GitCreatePrTool().execute("tu_1", {"title": "t", "body": "b"}, _tool_context(sandbox))

    assert not any("--draft" in cmd for cmd in sandbox.commands)


async def test_a_command_with_no_cwd_never_inherits_the_sandbox_default():
    class _Handle:
        async def wait(self):
            return _outcome()

    class _Commands:
        def __init__(self) -> None:
            self.kwargs: list[dict] = []

        async def run(self, cmd, **kwargs):
            self.kwargs.append(kwargs)
            return _Handle()

    class _Sdk:
        commands = _Commands()

    sdk = _Sdk()
    sandbox = E2BSandbox(sdk, api_key="k")

    await sandbox.run_command("git -C /home/user/repo rev-parse HEAD")
    await sandbox.run_command("ls", cwd="/home/user/repo")

    assert sdk.commands.kwargs[0]["cwd"] == "/"
    assert sdk.commands.kwargs[1]["cwd"] == "/home/user/repo"
    # The SDK's 60s default connection timeout must never apply: it killed
    # every command longer than a minute regardless of the timeout we set.
    assert all(kwargs["timeout"] == 0 for kwargs in sdk.commands.kwargs)


async def test_a_missing_test_runner_is_called_out_not_left_to_improvisation():
    """bug.md #14: `uv: command not found` was followed by a compileall pass
    reported as verification."""
    sandbox = FakeSandboxPort({"uv run": _outcome(exit_code=127, stderr="uv: command not found")})

    result = await RunTestSuiteTool().execute(
        "tu_1", {"framework": "pytest", "command": "uv run pytest"}, _tool_context(sandbox)
    )

    assert result.is_error is True
    assert "no tests ran" in result.content
    assert "Do not substitute a weaker check" in result.content


async def test_an_ordinary_test_failure_gets_no_runner_note():
    sandbox = FakeSandboxPort({"pytest": _outcome(exit_code=1, stdout="1 failed")})

    result = await RunTestSuiteTool().execute(
        "tu_1", {"framework": "pytest", "command": "pytest"}, _tool_context(sandbox)
    )

    assert "not installed" not in result.content
