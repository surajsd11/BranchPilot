"""
The independent verifier agent (claude/verification-gate-plan.md).

Runs after the fixer believes it's done and before git_create_pr is
allowed to actually execute (see SessionWorker._run_verification_gate in
loop/session_worker.py, which intercepts every git_create_pr call). This
is a *second, fresh* LLM conversation -- no memory of the fixer's own
reasoning or excuses, only the original issue text and a diff -- with a
deliberately restricted tool registry (build_verifier_tool_registry():
shell + search + run_test_suite + report_verification_result, no editor
or git-write tools) so it structurally cannot alter the state it's
judging.

It runs in the *same* E2B sandbox the fixer already used, not a second
one -- a second sandbox would mean a fresh clone + dependency reinstall
per verification attempt, which is real wall-clock cost with no
correctness benefit here, since a local `git reset --hard` to the
fixer's own last commit already removes the one thing worth guarding
against (uncommitted, possibly-rigged working-tree state) without a
network round-trip.

Uses LLMPort.stream(...) directly against its own message list, exactly
the way SessionWorker._summarize_history already does for compaction
(loop/session_worker.py) -- proof this is a supported, low-level side-call
primitive, not something coupled to a session's main conversation history.
"""

from __future__ import annotations

import dataclasses
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.llm.port import LLMPort, Usage, turn_to_content_blocks
from app.sandbox.e2b_sandbox import SandboxPort
from app.tools.base import ToolContext
from app.tools.registry import build_verifier_tool_registry
from app.tools.verification import CHECK_BASELINE_TOOL_NAME, REPORT_VERIFICATION_RESULT_TOOL_NAME
from app.verification.baseline import BaselineRunner

# Bounds a runaway verifier (e.g. one that keeps exploring without ever
# concluding) -- not a retry count for the fix itself, that's
# SessionWorker's `_verification_max_attempts`. This is turns *within one*
# verification attempt.
_MAX_VERIFIER_TURNS = 12

VERIFIER_SYSTEM_PROMPT = """\
You are an independent verifier for a coding agent's fix -- a separate reviewer, not the agent that \
wrote the fix. You were not involved in writing this change and have no stake in it looking correct; \
your only job is to determine, for yourself, whether it actually resolves the stated issue and does \
not break anything else.

You've been given the original issue text and a diff. Do not just read the diff and reason about \
whether it looks right -- actually run the project's test suite yourself with run_test_suite (prefer \
it over shell_exec for running tests; it applies a generous timeout automatically). If the issue \
describes a specific bug, first try to reproduce it with a targeted test run before checking whether \
the fix addresses it. Then run the full relevant test suite, not just the one obviously-relevant test \
-- a fix that passes the narrow case but breaks something else must be judged a failure. If dependencies \
need installing first, do that yourself with shell_exec before running tests.

**Judge newly-introduced failures, not pre-existing ones.** A failing suite is not automatically this \
fix's fault: many repos have tests that cannot pass in this sandbox at all, because they need a \
database or another service that is not available here. If the suite has any failures, you MUST run \
check_baseline with the exact same command before reporting a fail -- it runs that command at the \
commit this session started from, so you can see what was already broken. Report "fail" only for \
failures that are genuinely new. If the baseline is unavailable, say so in your verdict rather than \
guessing.

This is not permission to ignore a failing area. If the change touches code covered by an \
already-failing test, say so in your summary even when your verdict is pass -- the reviewer needs to \
know that part went unverified.

**When the suite cannot run here at all.** Some repos cannot execute their tests in this sandbox no \
matter what: they need a GPU, model weights, a paid API key, or dependencies too large to install \
within your time budget. That is not a failure of the fix, and reporting "fail" for it would block a \
correct change forever. In that case -- and only after actually attempting the run and hitting the \
wall -- report status "unverifiable", naming the blocker and quoting the real error. Before you do, \
still check everything you can: byte-compile or import the changed modules, run any tests that do not \
need the heavy setup (a unit-test subset, a module with mocked dependencies), run the linter or type \
checker if the repo has one, and read the diff carefully against the issue. Put what you checked in \
your summary and evidence. If anything you *can* run fails because of this change, that is a "fail", \
not "unverifiable". The command you report in tests_run is re-run at the base commit: if it passes \
there, the sandbox can run it, and "unverifiable" will be rejected.

You have no ability to edit files, commit, push, or message anyone -- only to inspect the repo and run \
commands. When you've reached a conclusion, call report_verification_result exactly once, as your last \
action. Never report "pass" without having actually executed the tests and read real output; a fix you \
merely reasoned about but didn't run is not verified.
"""


@dataclass
class VerificationResult:
    passed: bool
    summary: str
    tests_run: str
    evidence: str
    # Whether the verdict was reached against a known baseline, and what
    # that baseline looked like. Surfaced in the PR body: a reviewer
    # deserves to know when the gate passed on "no *new* failures" rather
    # than "everything is green" -- that is a genuinely weaker guarantee
    # and hiding it would be dishonest.
    baseline_checked: bool = False
    baseline_was_red: bool = False
    # The suite could not run in the sandbox at all (GPU, model weights,
    # paid API keys, multi-GB dependencies). Not a pass: the gate opens the
    # PR as a *draft* and says so, rather than either refusing a correct
    # change forever or presenting it as tested.
    unverifiable: bool = False
    blocker: str = ""


async def _reject_unverifiable(baseline: BaselineRunner, tests_run: str, blocker: str) -> str | None:
    """Why an `unverifiable` verdict cannot stand, or None if it can.

    The model's word alone is not enough here: "the tests can't run" is the
    easiest possible way out of a failing suite, and accepting it unchecked
    would turn the gate back into a prompt. So the claim is tested the same
    way the fail safety net tests a `fail` -- against the base commit, in
    this same sandbox. If the very command it says cannot run *passes*
    there, the environment is fine and the failure belongs to the change.
    A red or unavailable baseline is consistent with the claim and lets it
    stand.
    """
    if not tests_run or not blocker:
        return (
            "An \"unverifiable\" verdict needs both the command you attempted (tests_run) and what "
            "blocked it (blocker, quoting the real error). Report again with both, or report pass/fail."
        )
    run = await baseline.run(tests_run)
    if run.available and run.exit_code == 0:
        return (
            "That command passes at the commit this session started from, in this same sandbox -- so "
            "the environment can run it, and whatever fails now was introduced by this change.\n\n"
            f"{run.as_evidence()}\n\n"
            "Report again with report_verification_result: pass or fail, not unverifiable."
        )
    return None


async def _reset_working_tree(sandbox: SandboxPort, repo_dir: str) -> str:
    """Discards any uncommitted state in the sandbox's working tree before
    the verifier looks at anything, so it judges exactly what the fixer
    actually committed -- not whatever happens to still be sitting on
    disk (e.g. an uncommitted tweak to a test file). No network round-trip
    needed: resetting to the fixer's own local HEAD is enough, since the
    thing being guarded against is uncommitted local state, not a
    divergent remote."""
    sha_outcome = await sandbox.run_command(f"git -C {shlex.quote(repo_dir)} rev-parse HEAD", timeout=10)
    sha = sha_outcome.stdout.strip()
    await sandbox.run_command(f"git -C {shlex.quote(repo_dir)} reset --hard {shlex.quote(sha)}", timeout=30)
    return sha


async def run_verifier(
    llm: LLMPort,
    sandbox: SandboxPort,
    tool_context: ToolContext,
    issue_text: str,
    report_usage: Callable[[Usage | None], Awaitable[None]] | None = None,
    base_commit: str | None = None,
) -> VerificationResult:
    sha = await _reset_working_tree(sandbox, tool_context.repo_dir)

    # The runner is attached to the verifier's *own* copy of the context,
    # never the fixer's -- `check_baseline` moves the working tree to
    # another commit, which is not something the fixer should be able to
    # do to itself mid-task.
    baseline = BaselineRunner(sandbox, tool_context.repo_dir, base_commit)
    tool_context = dataclasses.replace(tool_context, baseline=baseline)

    diff_outcome = await sandbox.run_command(
        f"git -C {shlex.quote(tool_context.repo_dir)} diff "
        f"{shlex.quote(tool_context.base_branch)}...{shlex.quote(sha)}",
        timeout=30,
    )
    diff_summary = diff_outcome.stdout.strip() or "(no diff produced -- branch may already match base)"

    registry = build_verifier_tool_registry()
    messages: list[dict] = [
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Original issue/instruction this fix is supposed to resolve:\n"
                        f"{issue_text}\n\n"
                        "Diff of the fix (against the base branch):\n"
                        f"{diff_summary}"
                    ),
                }
            ],
        }
    ]

    # Tracked so a `fail` verdict reached *without* consulting the
    # baseline can be sent back once with the baseline in hand. The prompt
    # instructs the verifier to check; this is what stops the whole feature
    # from resting on it having complied.
    baseline_checked = False
    reconsidered = False

    for _ in range(_MAX_VERIFIER_TURNS):
        turn = None
        async for event in llm.stream(messages, registry.schemas(), system=VERIFIER_SYSTEM_PROMPT):
            if event.turn_complete:
                turn = event.turn_complete
                if report_usage:
                    await report_usage(turn.usage)
        if turn is None:
            return VerificationResult(
                passed=False, summary="verifier produced no output", tests_run="", evidence=""
            )

        messages.append({"role": "assistant", "content": turn_to_content_blocks(turn)})

        report = next((tu for tu in turn.tool_uses if tu.name == REPORT_VERIFICATION_RESULT_TOOL_NAME), None)
        if report is not None:
            status = report.input.get("status")
            passed = status == "pass"
            tests_run = report.input.get("tests_run", "")

            if status == "unverifiable":
                blocker = report.input.get("blocker", "").strip()
                rejection = await _reject_unverifiable(baseline, tests_run.strip(), blocker)
                if rejection is None:
                    baseline_run = baseline.results()[0] if baseline.results() else None
                    return VerificationResult(
                        passed=False,
                        summary=report.input.get("summary", ""),
                        tests_run=tests_run,
                        evidence=report.input.get("evidence", ""),
                        baseline_checked=bool(baseline_run and baseline_run.available),
                        baseline_was_red=bool(
                            baseline_run and baseline_run.available and baseline_run.exit_code != 0
                        ),
                        unverifiable=True,
                        blocker=blocker,
                    )
                if reconsidered:
                    # Already had its one extra round trip and still could
                    # not substantiate the claim -- that is a fail, never a
                    # silent pass.
                    return VerificationResult(
                        passed=False,
                        summary=f"unverifiable verdict rejected: {rejection.splitlines()[0]}",
                        tests_run=tests_run,
                        evidence=report.input.get("evidence", ""),
                    )
                reconsidered = True
                messages.append({"role": "user", "content": [{"type": "text", "text": rejection}]})
                continue

            if not passed and not baseline_checked and not reconsidered and tests_run.strip():
                # Safety net. A `fail` that never looked at the baseline is
                # exactly the refusal this whole feature exists to prevent,
                # and it is the one case where being wrong is expensive: the
                # fixer burns an attempt, and after three the session parks
                # for a human. So run the baseline ourselves, hand it over,
                # and let it decide again -- once. `reconsidered` bounds
                # this to a single extra round trip; a verifier that still
                # says fail with the baseline in front of it is taken at its
                # word.
                run = await baseline.run(tests_run.strip())
                if not run.available:
                    # No baseline to consult (no recorded base commit, or the
                    # checkout failed). Re-asking would burn a turn to tell it
                    # nothing it doesn't already know, so the verdict stands.
                    return VerificationResult(
                        passed=False,
                        summary=report.input.get("summary", ""),
                        tests_run=tests_run,
                        evidence=report.input.get("evidence", ""),
                    )
                reconsidered = True
                baseline_checked = True
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "Before that verdict stands: here is the same command run at the commit "
                                    "this session started from, before any of the agent's changes.\n\n"
                                    f"{run.as_evidence()}\n\n"
                                    "Report again with report_verification_result. Fail only for failures "
                                    "that are genuinely new -- anything already failing at the baseline is "
                                    "not this fix's doing."
                                ),
                            }
                        ],
                    }
                )
                continue

            baseline_run = next(iter(baseline.results()), None)
            return VerificationResult(
                passed=passed,
                summary=report.input.get("summary", ""),
                tests_run=tests_run,
                evidence=report.input.get("evidence", ""),
                baseline_checked=baseline_checked,
                baseline_was_red=bool(
                    baseline_run and baseline_run.available and baseline_run.exit_code != 0
                ),
            )

        if not turn.tool_uses:
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "You must conclude with report_verification_result -- call it now with your "
                                "verdict (pass or fail) based on what you've checked so far."
                            ),
                        }
                    ],
                }
            )
            continue

        tool_result_blocks = []
        for tool_use in turn.tool_uses:
            result = await registry.dispatch(tool_use.id, tool_use.name, tool_use.input, tool_context)
            if tool_use.name == CHECK_BASELINE_TOOL_NAME and (result.output or {}).get("available"):
                baseline_checked = True
            tool_result_blocks.append(result.as_tool_result_message()["content"][0])
        messages.append({"role": "user", "content": tool_result_blocks})

    return VerificationResult(
        passed=False, summary="verifier did not conclude within its turn budget", tests_run="", evidence=""
    )
