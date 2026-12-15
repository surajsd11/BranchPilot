"""
The independent verifier agent's forced-structured-output tool (see
app/verification/verifier.py) -- deliberately NOT registered in
build_tool_registry(); only build_verifier_tool_registry() includes it.
The verifier's own turn loop watches for a call to this tool by name and
treats its input as the final verdict, instead of parsing free text out
of the model's last message -- the same "force structured output via a
tool call" pattern the rest of this codebase already leans on elsewhere.
"""

from app.tools.base import Tool, ToolContext, ToolResult

REPORT_VERIFICATION_RESULT_TOOL_NAME = "report_verification_result"
CHECK_BASELINE_TOOL_NAME = "check_baseline"


class CheckBaselineTool(Tool):
    """Lets the verifier ask "was this already broken?" (see
    claude/verification-baseline-plan.md).

    Deliberately a tool the verifier calls rather than a comparison this
    code performs. Diffing test output into a set of failing test ids
    would need a per-framework parser -- pytest vs jest vs go test vs
    cargo -- and reintroduce exactly the framework guessing
    `run_test_suite` was built to avoid. The verifier is already an LLM
    reading test output; "which of these failures are new?" is squarely
    what it is good at, needs no parsing, and works for any language.
    """

    name = CHECK_BASELINE_TOOL_NAME
    description = (
        "Run a command at the commit this session started from, before any of the agent's changes -- to "
        "find out whether a test failure is pre-existing or was introduced by this fix. Use the EXACT same "
        "command you ran against the fix, so the two are comparable. Call this whenever the test suite "
        "fails: many repos have tests that cannot pass in this sandbox at all (a database or other service "
        "that isn't available here), and those must not be blamed on the fix. Cheap to call -- results are "
        "cached, and the working tree is restored automatically."
    )
    parameters = {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "The exact command to run at the base commit, e.g. 'pytest -q'",
            }
        },
        "required": ["command"],
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        runner = context.baseline
        if runner is None:
            return ToolResult(
                tool_use_id=tool_use_id,
                content=(
                    "no baseline is available for this session -- judge the failures on their own merits, "
                    "and say in your verdict that you could not check whether they were pre-existing"
                ),
            )
        run = await runner.run(input["command"])
        return ToolResult(
            tool_use_id=tool_use_id,
            content=run.as_evidence(),
            output={"available": run.available, "exit_code": run.exit_code, "command": run.command},
        )


class ReportVerificationResultTool(Tool):
    name = REPORT_VERIFICATION_RESULT_TOOL_NAME
    description = (
        "Report your final, independent verdict on whether this fix genuinely resolves the issue and "
        "the full relevant test suite passes. Call this exactly once, as your last action, only after "
        "you've actually run the tests yourself -- never before, and never based on anyone else's claim "
        "that it passes. Use status 'unverifiable' only when the suite cannot execute in this sandbox at "
        "all (see your instructions), never as a softer 'fail'."
    )
    parameters = {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["pass", "fail", "unverifiable"]},
            "blocker": {
                "type": "string",
                "description": (
                    "Required when status is 'unverifiable': what specifically stops the suite running "
                    "here (e.g. 'needs a CUDA GPU', 'requires OPENAI_API_KEY', 'torch install exceeds the "
                    "sandbox disk'), quoting the real error you hit"
                ),
            },
            "tests_run": {"type": "string", "description": "The exact command(s) you ran to verify this"},
            "summary": {
                "type": "string",
                "description": "One or two sentences: what you checked and why you reached this verdict",
            },
            "evidence": {
                "type": "string",
                "description": "Relevant output supporting your verdict (pass/fail counts, the specific failure, etc.)",
            },
        },
        "required": ["status", "tests_run", "summary", "evidence"],
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        # Never actually reached in normal operation -- verifier.py
        # intercepts a call to this tool by name before it would ever
        # reach ToolRegistry.dispatch. This body exists only so the class
        # satisfies Tool's contract if it's ever dispatched directly
        # (e.g. from a test).
        return ToolResult(tool_use_id=tool_use_id, content="verification result recorded")


def build_verification_tools() -> list[Tool]:
    return [ReportVerificationResultTool(), CheckBaselineTool()]
