"""Baseline-aware verification (claude/verification-baseline-plan.md).

The bug this exists to prevent: a correct change refused because the
sandbox has no Postgres, so 33 tests error the same way they error on the
base commit. The verifier had no baseline and, on the evidence it had,
correctly said no.
"""

import pytest

from app.tools.base import ToolContext
from app.tools.verification import CheckBaselineTool
from app.verification.baseline import BaselineRunner


class _Outcome:
    def __init__(self, stdout="", stderr="", exit_code=0):
        self.stdout, self.stderr, self.exit_code = stdout, stderr, exit_code


class _Sandbox:
    """Records every command, and models a real checkout by tracking HEAD."""

    def __init__(self, *, head="fixsha", results=None, fail_checkout=False, raise_on=None):
        self.head = head
        self.commands: list[str] = []
        self._results = results or {}
        self._fail_checkout = fail_checkout
        self._raise_on = raise_on

    async def run_command(self, cmd, *, cwd=None, timeout=None, **kwargs):
        self.commands.append(cmd)
        if self._raise_on and self._raise_on in cmd:
            raise RuntimeError("sandbox exploded")
        if "rev-parse HEAD" in cmd:
            return _Outcome(stdout=f"{self.head}\n")
        if "checkout" in cmd:
            if self._fail_checkout:
                return _Outcome(stderr="fatal: reference is not a tree", exit_code=1)
            self.head = cmd.split()[-1]
            return _Outcome()
        # A test command: what it returns depends on which commit we're on.
        return self._results.get(self.head, _Outcome(stdout="ran", exit_code=0))


def _runner(sandbox, base_commit="basesha"):
    return BaselineRunner(sandbox, "/repo", base_commit)


class TestBaselineRunner:
    @pytest.mark.asyncio
    async def test_runs_the_command_at_the_base_commit(self):
        sandbox = _Sandbox(results={"basesha": _Outcome(stdout="33 errors", exit_code=1)})
        run = await _runner(sandbox).run("pytest -q")
        assert run.available is True
        assert run.exit_code == 1
        assert "33 errors" in run.output

    @pytest.mark.asyncio
    async def test_working_tree_is_restored_afterwards(self):
        """The single most important property here: parking the tree on the
        base commit would silently discard everything the fixer built."""
        sandbox = _Sandbox(head="fixsha")
        await _runner(sandbox).run("pytest -q")
        assert sandbox.head == "fixsha"

    @pytest.mark.asyncio
    async def test_working_tree_is_restored_even_when_the_command_raises(self):
        sandbox = _Sandbox(head="fixsha", raise_on="pytest")
        with pytest.raises(RuntimeError):
            await _runner(sandbox).run("pytest -q")
        assert sandbox.head == "fixsha", "a crash mid-baseline must not strand the tree on the base commit"

    @pytest.mark.asyncio
    async def test_no_base_commit_is_reported_as_unavailable_not_as_green(self):
        """An unavailable baseline must never read as 'nothing was failing
        before' -- that would turn a missing anchor into a false pass."""
        run = await BaselineRunner(_Sandbox(), "/repo", None).run("pytest -q")
        assert run.available is False
        assert run.exit_code is None
        assert "Baseline unavailable" in run.as_evidence()

    @pytest.mark.asyncio
    async def test_failed_checkout_is_unavailable_and_leaves_the_tree_alone(self):
        sandbox = _Sandbox(head="fixsha", fail_checkout=True)
        run = await _runner(sandbox).run("pytest -q")
        assert run.available is False
        assert sandbox.head == "fixsha"

    @pytest.mark.asyncio
    async def test_results_are_cached_per_command(self):
        """Three verification attempts must not mean three full suite runs
        on the slowest path in the product."""
        sandbox = _Sandbox()
        runner = _runner(sandbox)
        await runner.run("pytest -q")
        first = len([c for c in sandbox.commands if c == "pytest -q"])
        await runner.run("pytest -q")
        assert len([c for c in sandbox.commands if c == "pytest -q"]) == first == 1

    @pytest.mark.asyncio
    async def test_a_different_command_is_not_served_from_cache(self):
        sandbox = _Sandbox()
        runner = _runner(sandbox)
        await runner.run("pytest -q")
        await runner.run("npm test")
        assert "npm test" in sandbox.commands

    @pytest.mark.asyncio
    async def test_evidence_states_which_commit_it_came_from(self):
        sandbox = _Sandbox(results={"basesha": _Outcome(stdout="boom", exit_code=2)})
        evidence = (await _runner(sandbox).run("pytest -q")).as_evidence()
        assert "base commit" in evidence
        assert "exit 2" in evidence

    @pytest.mark.asyncio
    async def test_huge_output_is_clipped_but_keeps_the_tail(self):
        """A test runner's failure summary lives at the end of its output."""
        tail = "SUMMARY: 3 failed"
        sandbox = _Sandbox(results={"basesha": _Outcome(stdout="x" * 40_000 + tail, exit_code=1)})
        run = await _runner(sandbox).run("pytest -q")
        assert tail in run.output
        assert "characters omitted" in run.output


def _ctx(baseline):
    return ToolContext(
        session_id="s1",
        sandbox=None,
        events=None,
        repo_id="r1",
        repo_full_name="o/r",
        repo_dir="/repo",
        default_branch="main",
        base_branch="main",
        secrets=None,
        github=None,
        record_pr_opened=None,
        baseline=baseline,
    )


class TestCheckBaselineTool:
    @pytest.mark.asyncio
    async def test_returns_the_baseline_evidence(self):
        sandbox = _Sandbox(results={"basesha": _Outcome(stdout="33 errors", exit_code=1)})
        result = await CheckBaselineTool().execute("t", {"command": "pytest -q"}, _ctx(_runner(sandbox)))
        assert "33 errors" in result.content
        assert result.output["available"] is True
        assert result.is_error is False

    @pytest.mark.asyncio
    async def test_missing_runner_is_an_answer_not_an_error(self):
        """The fixer's context has no runner. An error here would count
        toward the circuit breaker for what is a normal condition."""
        result = await CheckBaselineTool().execute("t", {"command": "pytest -q"}, _ctx(None))
        assert result.is_error is False
        assert "no baseline is available" in result.content

    @pytest.mark.asyncio
    async def test_tool_is_only_in_the_verifier_registry(self):
        from app.tools.registry import (
            build_planning_tool_registry,
            build_tool_registry,
            build_verifier_tool_registry,
        )

        assert "check_baseline" in {s["name"] for s in build_verifier_tool_registry().schemas()}
        # The fixer must not be able to move its own working tree to another
        # commit mid-task.
        assert "check_baseline" not in {s["name"] for s in build_tool_registry().schemas()}
        assert "check_baseline" not in {s["name"] for s in build_planning_tool_registry().schemas()}


class TestPrBodyHonesty:
    """A reviewer who isn't told the baseline was red will assume the gate
    proved a green suite. It didn't."""

    def _note(self, **kwargs):
        from types import SimpleNamespace

        from app.loop.session_worker import _baseline_note

        return _baseline_note(SimpleNamespace(**kwargs))

    def test_red_baseline_is_disclosed(self):
        note = self._note(baseline_checked=True, baseline_was_red=True)
        assert "already failing" in note
        assert "did not confirm a fully green suite" in note

    def test_clean_baseline_says_so(self):
        assert "clean baseline" in self._note(baseline_checked=True, baseline_was_red=False)

    def test_unchecked_baseline_claims_nothing(self):
        assert self._note(baseline_checked=False, baseline_was_red=False) == ""


class TestTheGateActuallyWiresItUp:
    """The unit tests above all call `run_verifier` directly, so they would
    happily pass while the *production* call site forgot to pass
    `base_commit` -- which is exactly what happened while building this.
    These assert the wiring itself."""

    def test_the_gate_passes_a_base_commit_to_the_verifier(self):
        import inspect

        from app.loop import session_worker

        source = inspect.getsource(session_worker.SessionWorker._run_verification_gate)
        assert "run_verifier(" in source
        assert "base_commit=" in source, (
            "the verification gate must hand run_verifier a base commit, or the baseline "
            "comparison silently never happens in production"
        )

    def test_run_verifier_accepts_a_base_commit(self):
        import inspect

        from app.verification.verifier import run_verifier

        assert "base_commit" in inspect.signature(run_verifier).parameters

    def test_the_worker_can_load_a_base_commit(self):
        from app.loop.session_worker import SessionWorker

        assert hasattr(SessionWorker, "_load_base_commit")
