"""
ToolRegistry: name -> Tool, and the one place that exports the canonical
tool schema shape (plan §4.2) that both LLM adapters translate from.
Deliberately doesn't know either provider's wire format exists.
"""

from app.tools.base import Tool, ToolContext, ToolResult
from app.tools.code_graph import build_code_graph_tools
from app.tools.editor import build_editor_tools
from app.tools.git_github import build_git_github_tools
from app.tools.plan import build_plan_tools, build_proposal_tools
from app.tools.search import build_search_tools
from app.tools.shell import build_shell_tools
from app.tools.test_runner import build_test_runner_tools
from app.tools.user_interaction import build_user_interaction_tools
from app.tools.verification import build_verification_tools


class ToolRegistry:
    def __init__(self, tools: list[Tool]) -> None:
        self._tools: dict[str, Tool] = {tool.name: tool for tool in tools}

    def schemas(self) -> list[dict]:
        return [
            {"name": tool.name, "description": tool.description, "parameters": tool.parameters}
            for tool in self._tools.values()
        ]

    async def dispatch(self, tool_use_id: str, name: str, input: dict, context: ToolContext) -> ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            # The model hallucinated a tool name -- feed that back as an
            # ordinary tool error so it can self-correct, same as any
            # other tool-level failure (e.g. str_replace's
            # zero-or-multiple-match case), rather than crashing the loop.
            return ToolResult(tool_use_id=tool_use_id, content=f"no such tool: {name!r}", is_error=True)
        return await tool.execute(tool_use_id, input, context)


def build_tool_registry() -> ToolRegistry:
    """Every tool group, freshly instantiated -- called once per session
    (never shared globally), since several tool groups hold session-scoped
    in-memory state (ShellTool's background-shell bookkeeping, EditorTool's
    undo stack)."""
    return ToolRegistry([
        *build_shell_tools(),
        *build_editor_tools(),
        *build_search_tools(),
        *build_code_graph_tools(),
        *build_git_github_tools(),
        *build_user_interaction_tools(),
        *build_plan_tools(),
        *build_test_runner_tools(),
    ])


def build_planning_tool_registry() -> ToolRegistry:
    """Plan mode's research phase (claude/plan-mode-plan.md).

    Read-and-run only: shell, search, the code graph, the test runner,
    `propose_plan`, and `message_user` (so the agent can still ask a
    clarifying question before proposing). Deliberately excludes
    `build_editor_tools()` and `build_git_github_tools()` -- an agent that
    has no `str_replace` in its schema cannot start coding before the user
    approves, whereas an agent merely *told* not to will sometimes do it
    anyway. Exactly the reasoning behind
    `build_verifier_tool_registry()` below.

    This is also what an explore-mode session would run against (see
    "Explore mode" in claude/feature-ideas.md) -- the registry is the
    shared piece between the two features.
    """
    return ToolRegistry([
        *build_shell_tools(),
        *build_search_tools(),
        *build_code_graph_tools(),
        *build_test_runner_tools(),
        *build_user_interaction_tools(),
        *build_proposal_tools(),
    ])


def build_verifier_tool_registry() -> ToolRegistry:
    """Restricted registry for the independent verifier agent
    (app/verification/verifier.py) -- read/run-only. Deliberately excludes
    build_editor_tools(), build_git_github_tools(),
    build_user_interaction_tools(), and build_plan_tools(): the verifier
    must not be able to edit files, push, message the user, or open the
    PR itself, only inspect the fix and run commands against it. This is
    what makes "independent" real rather than just a fresh conversation --
    the verifier structurally cannot alter the state it's judging."""
    return ToolRegistry([
        *build_shell_tools(),
        *build_search_tools(),
        *build_code_graph_tools(),
        *build_test_runner_tools(),
        *build_verification_tools(),
    ])
