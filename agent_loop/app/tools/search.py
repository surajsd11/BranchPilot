"""
Search tool group (item 2.1, claude/agent-experience-improvement-plan.md):
grep / glob_files -- before this, the only way to search the repo was
shell_exec running raw grep/find, which meant the model had to construct
correct shell quoting itself, got back unstructured output, and had no
`.gitignore` awareness (a `grep -r` over `node_modules/` is a realistic way
to blow the output-truncation budget in tools/base.py on pure noise).

Built on `git grep`/`git ls-files` rather than `ripgrep` deliberately --
`rg` being present in the E2B sandbox template is an unverified assumption
this codebase has never actually confirmed, whereas git is guaranteed
already working (the whole product depends on clone/commit/push). Both
`git grep` and `git ls-files` are `.gitignore`-aware by construction and
need zero new sandbox dependencies.
"""

import shlex

from app.tools.base import Tool, ToolContext, ToolResult, truncate_for_model


def _resolve(path: str, context: ToolContext) -> str:
    """Same convention as editor.py's `_resolve` -- model-supplied paths
    are almost always repo-relative."""
    return path if path.startswith("/") else f"{context.repo_dir}/{path}"


class GrepTool(Tool):
    name = "grep"
    description = (
        "Search file contents for a pattern across the repo (respects .gitignore). Returns matching "
        "file:line:text. Prefer this over shell_exec + grep -- it's already .gitignore-aware and gives "
        "structured output."
    )
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Text or basic regex pattern to search for"},
            "path": {"type": "string", "description": "File or directory to restrict the search to, defaults to the whole repo"},
            "case_insensitive": {"type": "boolean"},
        },
        "required": ["pattern"],
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        pattern = input["pattern"]
        path = input.get("path") or "."
        flags = "-n --untracked"
        if input.get("case_insensitive"):
            flags += " -i"
        # `-e` keeps a pattern that happens to start with `-` from being
        # misread as an option; `--` separates the pathspec from the
        # pattern the same way it separates flags from filenames anywhere
        # else in git's CLI.
        cmd = f"git grep {flags} -e {shlex.quote(pattern)} -- {shlex.quote(path)}"
        outcome = await context.sandbox.run_command(cmd, cwd=context.repo_dir, timeout=30)
        # git grep's exit code 1 means "ran fine, no matches" -- not an error.
        if outcome.exit_code not in (0, 1):
            return ToolResult(tool_use_id=tool_use_id, content=f"grep failed:\n{outcome.stderr}", is_error=True)
        content = outcome.stdout.strip() or "no matches"
        return ToolResult(tool_use_id=tool_use_id, content=truncate_for_model(content))


class GlobFilesTool(Tool):
    name = "glob_files"
    description = (
        "Find files by name/path pattern across the repo (respects .gitignore), e.g. '*.py' or "
        "'src/**/*.tsx'. Prefer this over shell_exec + find for locating files by name."
    )
    parameters = {
        "type": "object",
        "properties": {"pattern": {"type": "string"}},
        "required": ["pattern"],
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        pattern = input["pattern"]
        # Tracked files (--cached) + untracked-but-not-ignored ones
        # (--others --exclude-standard) -- together, everything a plain
        # `find` would show minus whatever .gitignore hides, with no
        # separate ignore-parsing logic needed since git already does it.
        cmd = f"git ls-files --cached --others --exclude-standard -- {shlex.quote(pattern)}"
        outcome = await context.sandbox.run_command(cmd, cwd=context.repo_dir, timeout=30)
        if outcome.exit_code != 0:
            return ToolResult(tool_use_id=tool_use_id, content=f"glob_files failed:\n{outcome.stderr}", is_error=True)
        content = outcome.stdout.strip() or "no files matched"
        return ToolResult(tool_use_id=tool_use_id, content=truncate_for_model(content))


def build_search_tools() -> list[Tool]:
    return [GrepTool(), GlobFilesTool()]
