"""
Plan tool group.

Originally (item F, claude/long-running-task-reliability-plan.md) this
was a single non-blocking `update_plan` -- a visible anchor the model
maintained as it worked, deliberately never a gate.

claude/plan-mode-plan.md adds a second, *blocking* tool in front of it:
`propose_plan`. The split is deliberate rather than one tool with a mode
flag. The model's only guidance is the tool description, and a single
tool whose blocking behaviour depends on an enum argument gets called
with the wrong enum; two tools with sharply different descriptions
("propose, then stop and wait" vs "record progress, keep working") is the
more reliable surface for one extra schema entry.

Neither tool enforces anything by itself. What actually makes the gate
real is the *registry*: during the researching/proposed phases
SessionWorker runs against `build_planning_tool_registry()`, which has no
editor or git-write tools in it at all. That mirrors
`build_verifier_tool_registry()` -- an agent structurally unable to edit
is not the same as an agent asked nicely not to.
"""

import hashlib

from app.tools.base import Tool, ToolContext, ToolResult

_STATUSES = ("pending", "in_progress", "done")
_MAX_STEPS = 25

_STEPS_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "What this step actually does, in one line"},
            "status": {"type": "string", "enum": list(_STATUSES)},
        },
        "required": ["text", "status"],
    },
    "description": "The full plan, in order -- resend every step each call, not just what changed.",
}


def _step_id(text: str) -> str:
    """A stable id derived from the step's text.

    Worker-assigned rather than model-supplied on purpose: asking the
    model to invent and then faithfully echo back an opaque id on every
    call is a reliability problem for zero benefit. Deriving it means the
    same step keeps the same id across calls without the model having to
    do anything, and a *reworded* step correctly reads as a different
    step -- which is the honest answer, since we genuinely cannot tell a
    rewording apart from a replacement.
    """
    return hashlib.sha1(text.strip().lower().encode("utf-8")).hexdigest()[:8]


def normalize_steps(raw: object) -> tuple[list[dict], str | None]:
    """Validate and canonicalize a plan payload.

    Returns `(steps, error)`. Errors come back to the model as an ordinary
    `is_error` tool result so it can self-correct -- the same treatment
    `str_replace` gives a zero-or-multiple-match edit -- rather than
    raising and burning a turn.
    """
    if not isinstance(raw, list) or not raw:
        return [], "a plan needs at least one step"
    if len(raw) > _MAX_STEPS:
        return [], f"a plan of more than {_MAX_STEPS} steps is too granular to be useful -- group them"

    steps: list[dict] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            return [], f"step {index + 1} is not an object with 'text' and 'status'"
        text = str(item.get("text") or "").strip()
        status = str(item.get("status") or "").strip()
        if not text:
            return [], f"step {index + 1} has empty text"
        if status not in _STATUSES:
            return [], f"step {index + 1} has status {status!r}; must be one of {', '.join(_STATUSES)}"
        step_id = _step_id(text)
        if step_id in seen_ids:
            return [], f"step {index + 1} duplicates an earlier step ({text!r})"
        seen_ids.add(step_id)
        steps.append({"id": step_id, "text": text, "status": status})

    in_progress = [step for step in steps if step["status"] == "in_progress"]
    if len(in_progress) > 1:
        # Not pedantry: the whole point of the plan panel is showing what
        # is happening *now*, and "three things at once" is either untrue
        # or means the steps are too coarse.
        return [], (
            f"{len(in_progress)} steps are marked in_progress; exactly one step should be in progress at a time"
        )
    return steps, None


def summarize(steps: list[dict]) -> str:
    return ", ".join(f"[{step['status']}] {step['text']}" for step in steps) or "(empty plan)"


class ProposePlanTool(Tool):
    name = "propose_plan"
    description = (
        "Propose your plan and STOP for the user's approval before doing any work. Research first "
        "(read the code, use repo_map/find_symbol/impact_of to understand what you're changing), then call "
        "this once with a concrete plan. You will not be able to edit files, commit, or push until the user "
        "approves. Keep it short -- steps the user can actually judge, not a restatement of the request. If "
        "the task is genuinely small, a one-step plan is a perfectly good plan."
    )
    parameters = {
        "type": "object",
        "properties": {
            "steps": _STEPS_SCHEMA,
            "summary": {
                "type": "string",
                "description": "One or two sentences on your approach and anything you had to decide.",
            },
        },
        "required": ["steps"],
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        steps, error = normalize_steps(input.get("steps"))
        if error:
            return ToolResult(tool_use_id=tool_use_id, content=f"plan rejected: {error}", is_error=True)

        summary = str(input.get("summary") or "").strip()
        await context.events.publish(
            context.session_id,
            {"type": "plan_update", "steps": steps, "phase": "proposed", "summary": summary},
        )
        # `blocked=True` is the same pause primitive message_user(BLOCK)
        # and the circuit breaker already use -- SessionWorker does the
        # actual waiting (which, under the current architecture, means
        # ending the turn and releasing the session). Deliberately not a
        # second pause mechanism.
        return ToolResult(
            tool_use_id=tool_use_id,
            content=f"plan proposed, waiting for the user's approval: {summarize(steps)}",
            blocked=True,
            output={"steps": steps, "summary": summary, "phase": "proposed"},
        )


class UpdatePlanTool(Tool):
    name = "update_plan"
    description = (
        "Update your progress against the approved plan -- mark a step done, mark the next one in_progress, "
        "or revise the plan when you learn something that changes it. The user watches this update live. "
        "NOT a blocking approval gate: keep working immediately after calling it. If the plan changes so "
        "fundamentally that the user's approval no longer covers it, call propose_plan again instead."
    )
    parameters = {
        "type": "object",
        "properties": {"steps": _STEPS_SCHEMA},
        "required": ["steps"],
    }

    async def execute(self, tool_use_id: str, input: dict, context: ToolContext) -> ToolResult:
        steps, error = normalize_steps(input.get("steps"))
        if error:
            return ToolResult(tool_use_id=tool_use_id, content=f"plan rejected: {error}", is_error=True)
        await context.events.publish(
            context.session_id, {"type": "plan_update", "steps": steps, "phase": "executing"}
        )
        return ToolResult(
            tool_use_id=tool_use_id,
            content=f"plan updated: {summarize(steps)}",
            output={"steps": steps, "phase": "executing"},
        )


def build_plan_tools() -> list[Tool]:
    return [ProposePlanTool(), UpdatePlanTool()]


def build_proposal_tools() -> list[Tool]:
    """Planning-phase registry only gets `propose_plan` -- there is no
    approved plan to update yet, so offering `update_plan` here would just
    be an extra way for the model to think it has made progress."""
    return [ProposePlanTool()]
