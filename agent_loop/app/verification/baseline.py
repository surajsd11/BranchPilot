"""
Baseline test runs: what the suite already looked like *before* this
session touched anything.

Why this exists (claude/verification-baseline-plan.md): the verification
gate refuses a PR whenever the test suite fails, and the verifier's own
prompt tells it to treat any failure as a failure. That is correct when
the suite would otherwise be green -- and completely wrong when it
cannot be. This repo's own suite reports `35 passed, 33 errors` inside a
sandbox, every error a `Connect call failed ('127.0.0.1', 5432)`, because
there is no Postgres there. Those 33 fail identically on the base commit.
The verifier had no way to know that, refused a correct change twice, and
parked the session.

So: run the same command at the commit the session branched from, and let
the verifier compare. Any repo whose tests need a service we cannot
provide -- a database, a broker, a cloud API -- is otherwise permanently
unable to open a PR through this agent, which is most real backends.

**The anchor is `sessions.base_commit`**, not the base *branch*. It is
written exactly once, by `_create_working_branch`, before the agent has
touched anything, and nothing the fixer does can move it. A baseline the
fixer could influence is a baseline the fixer can game -- and unlike
`origin/<base_branch>`, this cannot drift underneath us mid-session.
"""

from __future__ import annotations

import logging
import shlex
from dataclasses import dataclass

from app.sandbox.e2b_sandbox import SandboxPort

logger = logging.getLogger(__name__)

_CHECKOUT_TIMEOUT_SECONDS = 60
_DEFAULT_BASELINE_TIMEOUT_SECONDS = 600

# Same head+tail shape as tools/base.truncate_for_model, but applied here
# rather than reusing it: a baseline's *tail* is where the failure summary
# lives, and it goes into an LLM comparison, so it gets its own budget
# independent of the general tool-output cap.
_MAX_OUTPUT_CHARS = 6000


@dataclass
class BaselineRun:
    command: str
    exit_code: int | None
    output: str
    # False when the baseline could not be established at all (no known
    # base commit, checkout failed). Distinct from "ran and failed":
    # the verifier must not read an *unavailable* baseline as a green one.
    available: bool = True
    reason: str = ""

    def as_evidence(self) -> str:
        if not self.available:
            return f"Baseline unavailable: {self.reason}"
        verdict = "passed" if self.exit_code == 0 else f"failed (exit {self.exit_code})"
        return f"$ {self.command}\n[at the base commit, before this session] {verdict}\n\n{self.output}"


def _clip(text: str) -> str:
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    head, tail = _MAX_OUTPUT_CHARS // 3, _MAX_OUTPUT_CHARS - _MAX_OUTPUT_CHARS // 3
    omitted = len(text) - head - tail
    return f"{text[:head]}\n... [{omitted} characters omitted] ...\n{text[-tail:]}"


class BaselineRunner:
    """Runs a command at `base_commit` and puts the working tree back.

    Results are cached per command: a verification round may check the
    same suite more than once, and three verification attempts must not
    mean three full baseline runs -- that is the slowest path in the
    product paid three times over for an answer that cannot have changed
    (the base commit is immutable).
    """

    def __init__(self, sandbox: SandboxPort, repo_dir: str, base_commit: str | None) -> None:
        self._sandbox = sandbox
        self._repo_dir = repo_dir
        self._base_commit = base_commit
        self._cache: dict[str, BaselineRun] = {}

    def results(self) -> list[BaselineRun]:
        """Every baseline established so far, for reporting. Usually one."""
        return list(self._cache.values())

    async def run(self, command: str, timeout: float = _DEFAULT_BASELINE_TIMEOUT_SECONDS) -> BaselineRun:
        cached = self._cache.get(command)
        if cached is not None:
            return cached
        result = await self._run_uncached(command, timeout)
        self._cache[command] = result
        return result

    async def _run_uncached(self, command: str, timeout: float) -> BaselineRun:
        if not self._base_commit:
            return BaselineRun(
                command=command,
                exit_code=None,
                output="",
                available=False,
                reason="this session has no recorded base commit",
            )

        current = await self._sandbox.run_command(
            f"git -C {shlex.quote(self._repo_dir)} rev-parse HEAD", timeout=10
        )
        restore_to = current.stdout.strip()
        if not restore_to:
            return BaselineRun(
                command=command,
                exit_code=None,
                output="",
                available=False,
                reason="could not read the current commit, so the working tree could not be safely restored",
            )

        checkout = await self._sandbox.run_command(
            f"git -C {shlex.quote(self._repo_dir)} checkout --force --detach {shlex.quote(self._base_commit)}",
            timeout=_CHECKOUT_TIMEOUT_SECONDS,
        )
        if checkout.exit_code != 0:
            return BaselineRun(
                command=command,
                exit_code=None,
                output="",
                available=False,
                reason=f"could not check out the base commit: {checkout.stderr[:300]}",
            )

        try:
            outcome = await self._sandbox.run_command(command, cwd=self._repo_dir, timeout=timeout)
            return BaselineRun(
                command=command,
                exit_code=outcome.exit_code,
                output=_clip(f"{outcome.stdout}\n{outcome.stderr}".strip()),
            )
        finally:
            # Unconditional, and the single most important line in this
            # file. Leaving the tree parked on the base commit would
            # silently discard everything the fixer built -- a data-loss
            # bug dressed up as a verification failure. `finally` covers
            # the ordinary path, a command that raises, a sandbox that
            # disappears mid-run, and the task being cancelled.
            await self._restore(restore_to)

    async def _restore(self, sha: str) -> None:
        try:
            await self._sandbox.run_command(
                f"git -C {shlex.quote(self._repo_dir)} checkout --force --detach {shlex.quote(sha)}",
                timeout=_CHECKOUT_TIMEOUT_SECONDS,
            )
        except Exception:  # noqa: BLE001 -- log loudly; re-raising here would mask the original failure
            logger.exception("failed to restore the working tree to %s after a baseline run", sha)
