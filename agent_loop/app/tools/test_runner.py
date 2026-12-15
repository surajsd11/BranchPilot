"""
Test-runner tool group -- a purpose-built alternative to raw shell_exec
for running a project's test suite, used by both the fixer (self-check,
per system_prompt.py) and the independent verifier
(app/verification/verifier.py). Two things it buys over shell_exec: a
generous default timeout that doesn't depend on the model remembering to
raise one (shell_exec's own 120s default has silently killed real test
suites before -- see e2b_sandbox.py's docstring), and a name/description
that steers both agents toward one consistent path for test runs instead
of ad hoc shell commands.

Deliberately AI-driven, not heuristic-driven: this tool does not sniff
the repo for marker files to guess the framework. The model chooses
`framework` and the exact `command` to run, based on whatever it's
already seen exploring the repo (package.json, pyproject.toml, README,
CI config) -- more robust than hardcoded detection for nonstandard
layouts (monorepos, custom task runners), and there's no risk of
silently guessing wrong the way a heuristic could.
"""

import re

from app.tools.base import Tool, ToolContext, ToolResult, truncate_for_model

_DEFAULT_TEST_TIMEOUT_SECONDS = 600

# POSIX shells exit 127 when the command itself was not found. Distinct from
# every test failure: nothing ran at all.
_COMMAND_NOT_FOUND = 127

# Appended when the runner is missing (claude/Bugs/bug.md #14). Left to
# itself the model "recovered" from `uv: command not found` by running
# `python -m compileall` and reporting the work as checked -- a syntax check
# standing in for a test run, with nothing in the transcript saying so.
_RUNNER_MISSING_NOTE = (
    "NOTE: the test runner itself is not installed in this sandbox -- no tests ran. Install it "
    "(e.g. `pip install <tool>`, or the tool's own installer) and run this again. Do not substitute a "
    "weaker check such as a compile or syntax pass and present it as a test run; if the runner cannot "
    "be installed, say plainly that the tests were not run."
)

# Best-effort and purely cosmetic -- pass/fail is always decided from
# exit_code (reliable regardless of framework), never from these. This
# just makes the evidence text attached to a PR/verifier verdict more
# readable than raw stdout when a known framework's summary line happens
# to match.
_SUMMARY_PATTERNS = [
    re.compile(r"^\d+ (passed|failed|error|skipped).*$", re.MULTILINE),  # pytest
    re.compile(r"Tests:\s+.*$", re.MULTILINE),  # jest
    re.compile(r"^(ok|FAIL)\s+\S+.*$", re.MULTILINE),  # go test
    re.compile(r"^\d+ examples?, \d+ failures?.*$", re.MULTILINE),  # rspec and similar
]


def _extract_summary_line(stdout: str, stderr: str) -> str:
    combined = f"{stdout}\n{stderr}"
    for pattern in _SUMMARY_PATTERNS:
        match = pattern.search(combined)
        if match:
            return match.group(0).strip()
    return ""


class RunTestSuiteTool(Tool):
    name = "run_test_suite"
    description = (
        "Run the project's test suite (or a targeted subset) with a generous timeout, and get back "
        "structured pass/fail results. Prefer this over shell_exec for running tests -- you choose the "
        "framework and exact command based on what you've seen exploring the repo (package.json, "
        "pyproject.toml, CI config, etc.); this tool just runs it reliably and reports the outcome."
    )
    parameters = {
        "type": "object",
        "properties": {
            "framework": {
                "type": "string",
                "description": "The test framework/tool you determined this repo uses, e.g. 'pytest', 'jest', 'go test', 'cargo test'",
            },
            "command": {
                "type": "string",
                "description": (
                    "The exact command to run, e.g. 'pytest tests/ -k test_foo' to reproduce or target one "
                    "test, or 'pytest' for the full suite"
                ),
            },
            "path": {"type": "string", "description": "Working directory to run it from, defaults to the repo root"},
            "timeout": {
                "type": "integer",
                "description": (
                    f"Max seconds to wait. Defaults to {_DEFAULT_TEST_TIMEOUT_SECONDS} -- raise it further "
                    "for a genuinely slow suite rather than letting it time out."
                ),
            },
        },
        "required": ["framework", "command"],
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        framework = input["framework"]
        command = input["command"]
        cwd = input.get("path") or context.repo_dir
        timeout = input.get("timeout") or _DEFAULT_TEST_TIMEOUT_SECONDS

        outcome = await context.sandbox.run_command(command, cwd=cwd, timeout=timeout)
        summary_line = _extract_summary_line(outcome.stdout, outcome.stderr)

        content = (
            f"framework: {framework}\n"
            f"command: {command}\n"
            f"exit_code: {outcome.exit_code}\n"
            + (f"summary: {summary_line}\n" if summary_line else "")
            + f"stdout:\n{truncate_for_model(outcome.stdout)}\n"
            f"stderr:\n{truncate_for_model(outcome.stderr)}"
            + (f"\n\n{_RUNNER_MISSING_NOTE}" if outcome.exit_code == _COMMAND_NOT_FOUND else "")
        )
        return ToolResult(
            tool_use_id=tool_use_id,
            content=content,
            is_error=outcome.exit_code != 0,
            output={
                "framework": framework,
                "command": command,
                "exit_code": outcome.exit_code,
                "summary_line": summary_line,
                "stdout": outcome.stdout,
                "stderr": outcome.stderr,
            },
        )


def build_test_runner_tools() -> list[Tool]:
    return [RunTestSuiteTool()]
