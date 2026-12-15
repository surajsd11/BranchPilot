"""Fakes for LLMPort/SandboxPort (claude/test-suite-plan.md's Phase 2
convention: fakes, not mocks, for these two Protocol-based ports) --
scripted enough to drive app/verification/verifier.py's turn loop and the
shell/test-runner tools it dispatches through, without a real sandbox or
provider."""

from collections.abc import AsyncIterator

from app.llm.port import StreamEvent, ToolUseBlock, TurnResult
from app.sandbox.e2b_sandbox import CommandOutcome


class FakeLLMPort:
    """Yields one pre-scripted `TurnResult` per call to `stream()`, in
    order -- matches how verifier.py calls `llm.stream()` once per turn
    inside its own loop."""

    def __init__(self, turns: list[TurnResult]) -> None:
        self._turns = list(turns)
        self.calls: list[list[dict]] = []

    async def stream(
        self, messages: list[dict], tools: list[dict], system: str, cache_key: str | None = None
    ) -> AsyncIterator[StreamEvent]:
        self.calls.append(messages)
        if not self._turns:
            raise AssertionError("FakeLLMPort ran out of scripted turns")
        turn = self._turns.pop(0)
        yield StreamEvent(turn_complete=turn)


def text_turn() -> TurnResult:
    return TurnResult(stop_reason="end_turn", text="thinking...", tool_uses=[])


def tool_turn(name: str, input: dict, tool_use_id: str = "tu_1") -> TurnResult:
    return TurnResult(stop_reason="tool_use", text="", tool_uses=[ToolUseBlock(id=tool_use_id, name=name, input=input)])


class FakeSandboxPort:
    """Records every `run_command` call and returns a scripted
    `CommandOutcome` looked up by the first key in `outcomes` whose
    substring appears in the command -- good enough for asserting "the
    reset happened" / "the right test command ran" without modeling a
    real shell. Defaults to a successful empty outcome for anything
    unmatched (e.g. `git rev-parse`/`git reset`/`git diff`, which these
    tests don't care about the exact output of)."""

    def __init__(self, outcomes: dict[str, CommandOutcome] | None = None) -> None:
        self._outcomes = outcomes or {}
        self.commands: list[str] = []

    async def run_command(self, cmd: str, *, cwd: str | None = None, timeout: float = 120, **kwargs) -> CommandOutcome:
        self.commands.append(cmd)
        for key, outcome in self._outcomes.items():
            if key in cmd:
                return outcome
        return CommandOutcome(stdout="", stderr="", exit_code=0)

    async def start_background_command(self, *args, **kwargs):
        raise AssertionError("not exercised by these tests")

    async def read_background_output(self, *args, **kwargs):
        raise AssertionError("not exercised by these tests")

    async def write_stdin(self, *args, **kwargs):
        raise AssertionError("not exercised by these tests")

    async def kill_command(self, *args, **kwargs):
        raise AssertionError("not exercised by these tests")

    async def write_file(self, *args, **kwargs):
        raise AssertionError("not exercised by these tests")

    async def read_file(self, *args, **kwargs):
        raise AssertionError("not exercised by these tests")
