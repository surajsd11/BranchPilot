"""Plan mode (claude/plan-mode-plan.md).

Two layers are tested here, and the split matters:

  * the plan *tools* -- validation and normalization, pure functions with
    no worker or DB involved;
  * the *gate* -- which tools exist during the research phase. That one is
    the actual security property of this feature, so it is asserted by
    name rather than by behaviour, the same way the verifier's own
    restricted registry should be (and, when this was written, wasn't).
"""

import pytest

from app.tools.plan import ProposePlanTool, UpdatePlanTool, normalize_steps, summarize
from app.tools.registry import (
    build_planning_tool_registry,
    build_tool_registry,
    build_verifier_tool_registry,
)

# Everything that can change the repo, GitHub, or the user's view of the
# work. None of these may be reachable before a plan is approved.
WRITE_TOOLS = {
    "str_replace",
    "multi_edit",
    "create_file",
    "insert_at_line",
    "undo_edit",
    "git_create_pr",
}


class _FakeEvents:
    def __init__(self):
        self.published = []

    async def publish(self, session_id, event):
        self.published.append(event)


class _Ctx:
    def __init__(self):
        self.session_id = "s1"
        self.events = _FakeEvents()


class TestStepValidation:
    def test_steps_get_stable_ids_across_calls(self):
        first, _ = normalize_steps([{"text": "Add the endpoint", "status": "pending"}])
        second, _ = normalize_steps([{"text": "Add the endpoint", "status": "done"}])
        assert first[0]["id"] == second[0]["id"]

    def test_ids_are_insensitive_to_whitespace_and_case(self):
        a, _ = normalize_steps([{"text": "Add the endpoint", "status": "pending"}])
        b, _ = normalize_steps([{"text": "  add the ENDPOINT  ", "status": "pending"}])
        assert a[0]["id"] == b[0]["id"]

    def test_different_steps_get_different_ids(self):
        steps, _ = normalize_steps(
            [{"text": "One", "status": "pending"}, {"text": "Two", "status": "pending"}]
        )
        assert steps[0]["id"] != steps[1]["id"]

    def test_two_in_progress_steps_are_rejected(self):
        _, error = normalize_steps(
            [
                {"text": "One", "status": "in_progress"},
                {"text": "Two", "status": "in_progress"},
            ]
        )
        assert error and "in progress at a time" in error

    def test_one_in_progress_step_is_fine(self):
        steps, error = normalize_steps(
            [{"text": "One", "status": "in_progress"}, {"text": "Two", "status": "pending"}]
        )
        assert error is None and len(steps) == 2

    def test_empty_plan_is_rejected(self):
        assert normalize_steps([])[1] is not None
        assert normalize_steps(None)[1] is not None

    def test_unknown_status_is_rejected(self):
        _, error = normalize_steps([{"text": "One", "status": "finished"}])
        assert error and "must be one of" in error

    def test_empty_step_text_is_rejected(self):
        _, error = normalize_steps([{"text": "   ", "status": "pending"}])
        assert error and "empty text" in error

    def test_duplicate_steps_are_rejected(self):
        _, error = normalize_steps(
            [{"text": "Same", "status": "pending"}, {"text": "same", "status": "pending"}]
        )
        assert error and "duplicates" in error

    def test_absurdly_long_plans_are_rejected(self):
        _, error = normalize_steps([{"text": f"Step {i}", "status": "pending"} for i in range(60)])
        assert error and "too granular" in error

    def test_summarize_is_readable(self):
        steps, _ = normalize_steps([{"text": "Do it", "status": "done"}])
        assert summarize(steps) == "[done] Do it"


class TestProposePlanTool:
    @pytest.mark.asyncio
    async def test_proposing_blocks_the_session(self):
        result = await ProposePlanTool().execute(
            "t1", {"steps": [{"text": "Do the thing", "status": "pending"}], "summary": "why"}, _Ctx()
        )
        assert result.blocked is True
        assert result.is_error is False
        assert result.output["phase"] == "proposed"
        assert result.output["summary"] == "why"

    @pytest.mark.asyncio
    async def test_invalid_plan_is_a_normal_tool_error_not_a_block(self):
        """The model must get a chance to self-correct rather than the
        session pausing on a malformed proposal."""
        result = await ProposePlanTool().execute("t1", {"steps": []}, _Ctx())
        assert result.is_error is True
        assert result.blocked is False

    @pytest.mark.asyncio
    async def test_proposal_publishes_a_plan_update_event(self):
        ctx = _Ctx()
        await ProposePlanTool().execute("t1", {"steps": [{"text": "A", "status": "pending"}]}, ctx)
        assert ctx.events.published[0]["type"] == "plan_update"
        assert ctx.events.published[0]["phase"] == "proposed"


class TestUpdatePlanTool:
    @pytest.mark.asyncio
    async def test_updating_never_blocks(self):
        result = await UpdatePlanTool().execute(
            "t1", {"steps": [{"text": "A", "status": "done"}]}, _Ctx()
        )
        assert result.blocked is False
        assert result.output["steps"][0]["status"] == "done"

    @pytest.mark.asyncio
    async def test_invalid_update_is_rejected_with_a_reason(self):
        result = await UpdatePlanTool().execute("t1", {"steps": [{"text": "A", "status": "nope"}]}, _Ctx())
        assert result.is_error is True
        assert "must be one of" in result.content


class TestTheGateItself:
    """The actual security property: what a not-yet-approved agent can reach."""

    def _names(self, registry):
        return {schema["name"] for schema in registry.schemas()}

    def test_planning_registry_has_no_write_tools(self):
        assert not (self._names(build_planning_tool_registry()) & WRITE_TOOLS)

    def test_planning_registry_cannot_update_plan_only_propose(self):
        names = self._names(build_planning_tool_registry())
        assert "propose_plan" in names
        assert "update_plan" not in names

    def test_planning_registry_can_still_read_and_run(self):
        names = self._names(build_planning_tool_registry())
        # Research is useless without the ability to look at the code.
        for tool in ("grep", "glob_files", "shell_exec", "repo_map", "find_symbol", "impact_of"):
            assert tool in names

    def test_planning_registry_can_still_ask_the_user_a_question(self):
        assert "message_user" in self._names(build_planning_tool_registry())

    def test_full_registry_has_everything(self):
        names = self._names(build_tool_registry())
        assert WRITE_TOOLS <= names
        assert {"propose_plan", "update_plan"} <= names

    def test_verifier_registry_still_cannot_write(self):
        """Pre-existing property, previously untested -- the verifier is
        'independent' only because it structurally cannot edit what it
        judges."""
        names = self._names(build_verifier_tool_registry())
        assert not (names & WRITE_TOOLS)
        assert "message_user" not in names
        assert "report_verification_result" in names

    def test_code_graph_is_available_to_the_verifier_too(self):
        assert "impact_of" in self._names(build_verifier_tool_registry())


# ---------------------------------------------------------------------------
# The worker's phase machine.
#
# Built with `object.__new__` and only the attributes each method actually
# touches, rather than a full SessionWorker: the real constructor wants a
# sandbox, an LLM, a GitHub app and a DB engine, none of which these
# methods use. This tests the real methods, not a reimplementation.
# ---------------------------------------------------------------------------

from app.loop.session_worker import PLAN_APPROVAL_MARKER, SessionWorker  # noqa: E402
from app.tools.registry import build_tool_registry as _full_registry  # noqa: E402


def _worker(*, plan_mode=True, phase="researching", plans=None, history=None):
    worker = object.__new__(SessionWorker)
    worker.session_id = "s1"
    worker._plan_mode = plan_mode
    worker._plan_phase = phase
    worker._plans = plans if plans is not None else []
    worker._history = history if history is not None else []
    worker._tools = _full_registry()
    worker._last_plan_steps = None
    worker._tool_calls_since_plan_update = 0
    worker._plan_drift_nudge_sent = False
    worker._saved = []

    async def _save():
        worker._saved.append((worker._plan_phase, [dict(p) for p in worker._plans]))

    worker._save_plan_state = _save
    worker._events = _FakeEvents()
    return worker


def _user(text):
    return {"role": "user", "content": [{"type": "text", "text": text}]}


class TestApprovalDetection:
    def test_marker_in_the_latest_user_message_is_an_approval(self):
        worker = _worker(history=[_user("do it"), _user(f"{PLAN_APPROVAL_MARKER} looks good")])
        assert worker._latest_user_text_has_approval() is True

    def test_free_text_reply_is_not_an_approval(self):
        """Deliberate: guessing at 'yes ok go ahead' in the permissive
        direction would hand an unapproved agent the editor tools."""
        worker = _worker(history=[_user("do it"), _user("yes go ahead")])
        assert worker._latest_user_text_has_approval() is False

    def test_an_older_approval_does_not_count_for_a_newer_message(self):
        worker = _worker(
            history=[_user(f"{PLAN_APPROVAL_MARKER} yes"), _user("actually, change the approach")]
        )
        assert worker._latest_user_text_has_approval() is False

    def test_tool_result_turns_are_skipped_when_looking_for_the_reply(self):
        worker = _worker(
            history=[
                _user(f"{PLAN_APPROVAL_MARKER} go"),
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]},
            ]
        )
        assert worker._latest_user_text_has_approval() is True

    def test_no_user_messages_at_all_is_not_an_approval(self):
        assert _worker(history=[])._latest_user_text_has_approval() is False


class TestGateEnforcement:
    def test_gate_is_active_while_researching(self):
        assert _worker(phase="researching")._plan_gate_active is True

    def test_gate_is_active_while_proposed(self):
        assert _worker(phase="proposed")._plan_gate_active is True

    def test_gate_lifts_once_approved(self):
        assert _worker(phase="approved")._plan_gate_active is False

    def test_gate_is_never_active_when_plan_mode_is_off(self):
        assert _worker(plan_mode=False, phase="researching")._plan_gate_active is False

    def test_write_tools_are_hidden_from_the_model_while_gated(self):
        names = {s["name"] for s in _worker(phase="researching")._visible_schemas()}
        assert not (names & WRITE_TOOLS)
        assert "propose_plan" in names

    def test_every_tool_is_visible_once_approved(self):
        names = {s["name"] for s in _worker(phase="approved")._visible_schemas()}
        assert WRITE_TOOLS <= names

    def test_every_tool_is_visible_when_plan_mode_is_off(self):
        names = {s["name"] for s in _worker(plan_mode=False)._visible_schemas()}
        assert WRITE_TOOLS <= names


class TestPlanLifecycle:
    @pytest.mark.asyncio
    async def test_proposal_is_recorded_and_phase_moves_to_proposed(self):
        worker = _worker()
        await worker._record_proposed_plan([{"id": "a", "text": "A", "status": "pending"}], "why")
        assert worker._plan_phase == "proposed"
        assert len(worker._plans) == 1
        assert worker._plans[0]["approved"] is False
        assert worker._saved  # persisted, not just held in memory

    @pytest.mark.asyncio
    async def test_reproposing_before_approval_revises_rather_than_appends(self):
        """Several rounds of propose/change-request must collapse into the
        one plan the task eventually runs under."""
        worker = _worker()
        await worker._record_proposed_plan([{"id": "a", "text": "A", "status": "pending"}], "")
        await worker._record_proposed_plan([{"id": "b", "text": "B", "status": "pending"}], "")
        assert len(worker._plans) == 1
        assert worker._plans[0]["steps"][0]["text"] == "B"

    @pytest.mark.asyncio
    async def test_reproposing_after_approval_starts_a_new_plan(self):
        worker = _worker()
        await worker._record_proposed_plan([{"id": "a", "text": "A", "status": "pending"}], "")
        await worker._approve_current_plan()
        await worker._record_proposed_plan([{"id": "b", "text": "B", "status": "pending"}], "")
        assert len(worker._plans) == 2
        assert worker._plans[0]["approved"] is True

    @pytest.mark.asyncio
    async def test_approval_flips_phase_and_marks_the_plan(self):
        worker = _worker()
        await worker._record_proposed_plan([{"id": "a", "text": "A", "status": "pending"}], "")
        await worker._approve_current_plan()
        assert worker._plan_phase == "approved"
        assert worker._plans[-1]["approved"] is True
        assert worker._events.published[-1]["phase"] == "approved"

    @pytest.mark.asyncio
    async def test_progress_updates_the_current_plan_in_place(self):
        worker = _worker()
        await worker._record_proposed_plan([{"id": "a", "text": "A", "status": "pending"}], "")
        await worker._approve_current_plan()
        await worker._record_plan_progress([{"id": "a", "text": "A", "status": "done"}])
        assert len(worker._plans) == 1
        assert worker._plans[0]["steps"][0]["status"] == "done"
        assert worker._plans[0]["approved"] is True

    @pytest.mark.asyncio
    async def test_update_plan_without_plan_mode_still_records_a_plan(self):
        worker = _worker(plan_mode=False)
        await worker._record_plan_progress([{"id": "a", "text": "A", "status": "pending"}])
        assert worker._plans[0]["approved"] is True


class TestDriftNudge:
    def _drifted(self, worker, calls):
        worker._tool_calls_since_plan_update = calls
        worker._maybe_nudge_plan_drift()
        return worker._history

    def test_no_nudge_before_the_threshold(self):
        assert self._drifted(_worker(phase="approved"), 5) == []

    def test_nudge_after_the_threshold(self):
        history = self._drifted(_worker(phase="approved"), 50)
        assert len(history) == 1
        assert "without updating your plan" in history[0]["content"][0]["text"]

    def test_nudge_fires_only_once(self):
        worker = _worker(phase="approved")
        self._drifted(worker, 50)
        self._drifted(worker, 80)
        assert len(worker._history) == 1

    def test_no_nudge_while_still_awaiting_approval(self):
        """Nothing has been approved yet, so there is no progress to
        report -- nagging here would be noise."""
        assert self._drifted(_worker(phase="proposed"), 50) == []

    def test_no_nudge_when_plan_mode_is_off(self):
        assert self._drifted(_worker(plan_mode=False, phase="approved"), 50) == []
