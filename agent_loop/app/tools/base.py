"""
Tool ABC + ToolResult + ToolContext -- the Strategy pattern `ToolRegistry`
(registry.py) dispatches through. `SessionWorker` never has a per-tool
`if`; it looks a `Tool` up by name and calls `execute()` uniformly.

One deliberate extension beyond the plan doc's `execute(input, sandbox)`
signature: `ToolContext` bundles more than just the sandbox, because two
tool groups genuinely need more than filesystem/shell access --
UserInteractionTool's `list_secrets` needs the repo's secrets, and
GitGithubTool's direct-API tools need the installation's GitHub client
and repo identity. Still exactly one dispatch point, still no per-tool
branching in SessionWorker -- just a richer (and still uniform) bag of
per-session context every tool gets, whether it uses all of it or not.
"""

import uuid
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.sandbox.e2b_sandbox import SandboxPort

if TYPE_CHECKING:
    from app.events.publisher import EventPublisher
    from app.graph.builder import CodeIndexBuilder
    from app.verification.baseline import BaselineRunner
    from app.repositories.secret_repository import SecretRepository
    from app.tools.git_github import GithubApiClient


@dataclass
class ToolContext:
    session_id: uuid.UUID
    sandbox: SandboxPort
    events: "EventPublisher"
    repo_id: uuid.UUID
    repo_full_name: str  # "owner/name"
    repo_dir: str  # absolute path the repo was cloned into, inside the sandbox
    default_branch: str  # the *repo's* overall default branch -- not necessarily this session's own base
    # What this session's own working branch was created from -- what
    # git_create_pr opens the PR against. Distinct from `default_branch`:
    # a session can be based on any existing branch, not only the repo's
    # default one (claude/session-resume-plan.md).
    base_branch: str
    secrets: "SecretRepository"
    github: "GithubApiClient"
    # Bound closure (constructed once by SessionWorker) that persists a
    # newly-opened PR's branch/number/url straight to the `sessions` row
    # -- the one piece of DB-write access a tool needs beyond what
    # `SandboxPort`/`EventPublisher` already cover. Only `git_create_pr`
    # calls this; every other tool ignores it.
    record_pr_opened: Callable[[str, int, str], Awaitable[None]]
    # The session's code graph (claude/code-graph-plan.md), owned by
    # SessionWorker and built in the background at clone time. Optional
    # rather than required so every existing test fake and the verifier's
    # own restricted context stay valid without constructing an index --
    # the graph tools handle `None` as an ordinary "unavailable" answer.
    code_index: "CodeIndexBuilder | None" = None
    # Set only on the context handed to the independent verifier
    # (app/verification/verifier.py replaces it in), never on the fixer's
    # -- `check_baseline` exists solely in the verifier's registry, and
    # the fixer has no business moving the working tree to another commit.
    baseline: "BaselineRunner | None" = None


@dataclass
class ToolResult:
    tool_use_id: str
    content: str  # what the LLM sees inside the tool_result content block
    is_error: bool = False
    # Only ever True for message_user with block_on_user_response=="BLOCK"
    # -- SessionWorker checks this after every dispatch and pauses on its
    # own `asyncio.Queue` when it's set (plan §7); the tool itself never
    # does the waiting.
    blocked: bool = False
    # Only ever True for message_user with block_on_user_response=="DONE"
    # -- the one explicit, model-driven signal that a session is actually
    # finished and safe to tear down (plan §4's original
    # BLOCK|DONE|NONE). Without this, SessionWorker has no way to tell
    # "genuinely complete" apart from "the model stopped talking
    # mid-task" -- both look identical (a turn with no tool_use) -- and
    # has to treat every such turn as an implicit pause instead, which
    # would leave finished sessions blocked forever with no reaper yet
    # built to reclaim them.
    done: bool = False
    # Structured form persisted to `tool_calls.output` -- defaults to
    # wrapping `content` when a tool has nothing richer to offer.
    output: dict | None = None

    def __post_init__(self) -> None:
        if self.output is None:
            self.output = {"content": self.content}

    def as_tool_result_message(self) -> dict:
        """The canonical stored/replayed content-block shape (see
        cloudagent_core/db/models.py's comment on Message.content) for
        feeding this result back into the next LLM call."""
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": self.tool_use_id,
                    "content": self.content,
                    "is_error": self.is_error,
                }
            ],
        }


class Tool(ABC):
    name: str
    description: str
    parameters: dict  # JSON Schema, canonical shape -- see llm/port.py's module docstring

    @abstractmethod
    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult: ...


# claude/long-running-task-reliability-plan.md item D(1) -- caps what gets
# *resent to the LLM on every subsequent turn*, not what's persisted.
# ToolResult.output (-> tool_calls.output, via SessionWorker._dispatch)
# always keeps the untruncated version for the live workspace view --
# only the `content` field callers feed back into history should ever be
# truncated.
_TRUNCATE_HEAD_CHARS = 2000
_TRUNCATE_TAIL_CHARS = 2000


def truncate_for_model(text: str) -> str:
    """Head+tail, not a hard cutoff -- the most useful parts of a long
    command's output are usually the very end (the actual error/result)
    and sometimes the very start (what was being attempted), so a plain
    "first N chars" truncation would silently throw away exactly the part
    that mattered most. An explicit omitted-count marker rather than just
    trailing off, so the model knows real content was cut rather than
    reading the tail as if it were the whole thing."""
    total = len(text)
    if total <= _TRUNCATE_HEAD_CHARS + _TRUNCATE_TAIL_CHARS:
        return text
    omitted = total - _TRUNCATE_HEAD_CHARS - _TRUNCATE_TAIL_CHARS
    return (
        f"{text[:_TRUNCATE_HEAD_CHARS]}\n"
        f"... [{omitted} characters omitted -- this is truncated for context size, not what actually ran] ...\n"
        f"{text[-_TRUNCATE_TAIL_CHARS:]}"
    )
