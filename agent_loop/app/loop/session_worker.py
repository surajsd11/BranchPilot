"""
SessionWorker: the loop itself (plan §7) -- one instance per active
session, running as a background `asyncio.Task`. Owns the live
conversation history in memory for its whole lifetime (NFR-21: a crash
recovery rehydrate, `initial_message=None`, is the *only* path that ever
re-reads full history from Postgres).

Long-lived-task DB access note, not spelled out in the plan doc's
pseudocode: unlike backend's request-scoped `AsyncSession` (one per HTTP
request, closed when the request ends), a `SessionWorker` can run for
hours. Holding one `AsyncSession`/transaction open that whole time would
mean an idle connection pinned out of the pool indefinitely and, worse,
a crash losing every write since the last commit -- exactly what
"persist every turn immediately" is supposed to prevent. So every
persistence method below opens its own short-lived `db_session_scope`
(commit-per-call), the same helper backend already uses per-request,
just called far more often here instead of once per request.
"""

import asyncio
import logging
import shlex
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from cloudagent_core.db.session import db_session_scope
from sqlalchemy import text
from cloudagent_core.github_app import GithubApp

from app.events.publisher import EventPublisher
from app.exceptions import RecoveryExhausted, SandboxUnreachableError, SessionFenced, TurnBlocked
from app.graph.builder import CodeIndexBuilder
from app.llm.port import LLMPort, ToolUseBlock, Usage, turn_to_content_blocks
from app.repositories.coordination_repository import CoordinationRepository
from app.repositories.event_repository import EventRepository
from app.repositories.sandbox_repository import SandboxRepository
from app.repositories.secret_repository import SecretRepository
from app.repositories.session_repository import SessionRepository
from app.sandbox.e2b_sandbox import E2BSandbox, SandboxPort
from app.system_prompt import build_system_prompt
from app.tools.base import ToolContext, ToolResult
from app.tools.git_github import GitCreatePrTool, GithubApiClient
from app.tools.registry import ToolRegistry, build_planning_tool_registry
from app.verification.verifier import run_verifier

logger = logging.getLogger(__name__)

_REPO_DIR = "/home/user/repo"

# --- Plan mode (claude/plan-mode-plan.md) ----------------------------------
# The literal string the Approve button sends. Approval has to be an
# explicit, machine-checkable signal rather than something inferred from
# the reply text: guessing "yes ok go ahead" with a regex is exactly the
# kind of approximation this gate exists to avoid, and guessing wrong in
# the permissive direction hands an unapproved agent the editor tools.
# Free-text replies therefore leave the session in `proposed`, and the
# agent is told to ask for an explicit approval (see `_plan_gate_notice`).
PLAN_APPROVAL_MARKER = "[plan-approved]"

# Which tools exist during the research phase. Derived from the registry
# builder rather than written out again here so the two can never drift,
# and so explore mode (claude/feature-ideas.md) reuses the same
# definition. Filtering one live registry rather than swapping in a second
# one is deliberate: several tool groups hold session state (ShellTool's
# background-shell bookkeeping, EditorTool's undo stack), and a second
# registry would quietly give the session a second, empty copy of it.
_PLANNING_TOOL_NAMES = frozenset(tool["name"] for tool in build_planning_tool_registry().schemas())

# Tool calls allowed to pass without any plan activity before the model is
# reminded that its plan has gone stale. Same shape as the uncommitted-work
# nudge below (one-shot, reset on the next real plan update) -- a repeating
# reminder would just become noise the model learns to talk past.
_PLAN_DRIFT_THRESHOLD = 25

# Injected when a user replies to a pending proposal with something that
# isn't the approval marker. Deliberately explicit about *why* the tools
# are missing: without it the model reads a shrunken tool list as a bug
# and starts trying to work around it with shell_exec.
_PLAN_GATE_NOTICE = (
    "[plan mode] Your plan has not been approved yet, so you still do not have file-editing, commit, or "
    "PR tools. If the user asked for changes, revise and call propose_plan again. If they asked a "
    "question, answer it with message_user and then re-propose. If they meant to approve, ask them to "
    "click Approve on the plan -- an approval has to be explicit before you can start changing code."
)
_MAX_SANDBOX_RECOVERY_ATTEMPTS = 2
# Item E, claude/long-running-task-reliability-plan.md -- the circuit
# breaker for a stuck/repeating agent. Nothing before this counted
# consecutive tool-call failures at all; a model that fails, retries a
# slightly different variant, fails again could burn its whole time
# budget with nothing signaling it happened.
_MAX_CONSECUTIVE_TOOL_FAILURES = 10
# Complements the consecutive-failure counter above -- found to have a
# real blind spot in production (claude/Bugs/Aug22.md): a verification
# step (a migration, a test run) that keeps failing but has ordinary
# successful file edits interleaved between attempts never trips the
# consecutive counter, since every success resets it to zero, even
# though the actual verification is genuinely stuck the whole time. This
# tracks failures *of the same tool* in a rolling time window instead --
# not reset by an unrelated tool's success, only aged out by time, which
# is what "even non-consecutively" requires.
_VERIFICATION_STUCK_WINDOW = timedelta(minutes=10)
_VERIFICATION_STUCK_MAX_FAILURES = 6
# Editor-tool names whose successful dispatch actually changed a file on
# disk -- open_file is deliberately excluded (read-only, nothing to
# notify about). Drives the lightweight `file_edit` SSE notification in
# `_dispatch` -- see claude/live-workspace-view-plan.md §3.1 for why that
# event carries no diff body (a prior draft did, and pushed it to every
# connected browser tab regardless of who was watching).
_FILE_WRITE_TOOLS = frozenset({"str_replace", "multi_edit", "create_file", "insert_at_line", "undo_edit"})
# Shell tools whose completion might have changed files on disk without
# going through one of the tools above -- `npm install` writing a
# lockfile, a formatter rewriting a file, a codegen script. Drives the
# git-status-diff sync below (claude/live-workspace-v2.md §3), which is
# how those changes still reach the browser without a raw filesystem
# watch.
_SHELL_SYNC_TOOLS = frozenset({"shell_exec", "shell_view"})

# Idle/blocked pause-resume (claude/long-running-task-reliability-plan.md
# §A). How long a paused sandbox's snapshot is kept before backend's
# sweep job (backend/app/services/sandbox_sweep.py) deletes it; E2B does
# not auto-expire paused sandboxes on its own.
_PAUSED_SANDBOX_RETENTION = timedelta(days=7)
# `GithubApp.mint_installation_token`'s own documented TTL -- a token
# minted on resume is recorded against this so a future check can know
# without guessing whether a reconnect needs a re-mint.
_INSTALLATION_TOKEN_TTL = timedelta(hours=1)
# How often an actively-working session's sandbox timeout gets pushed
# forward via `set_timeout()` -- throttled well below the timeout itself
# so this doesn't cost an E2B API round-trip on every single tool call.
_TIMEOUT_EXTEND_INTERVAL = timedelta(minutes=5)
_ACTIVE_SANDBOX_TIMEOUT_SECONDS = 1800
# How far forward `Sandbox.expires_at` gets pushed on resume and on every
# active-timeout extension -- deliberately the same window as backend's
# `_SANDBOX_MAX_LIFETIME` (backend/app/services/sandbox_orchestrator.py),
# kept as a separate constant here rather than a cross-service import
# since the two services don't share config, but must be changed
# together if either ever changes. This is the coarse, slow-moving DB
# safety-net ceiling the sweep job checks -- distinct from
# `_ACTIVE_SANDBOX_TIMEOUT_SECONDS` above, which is E2B's own much
# tighter internal liveness timeout.
_ORPHAN_SAFETY_NET_WINDOW = timedelta(hours=4)

# Uncommitted-work safety net (claude/Bugs/Aug22.md) -- a real session
# lost 13 minutes of genuine backend work when the sandbox crashed mid-task
# with nothing committed, despite the system prompt already saying to
# commit incrementally. Two independent levers, sharing the same
# tracked-paths state: a reminder injected into history once the
# uncommitted count crosses the lower threshold (a nudge, not an action),
# and an actual automatic `git commit` checkpoint if it's ignored long
# enough to cross the higher threshold or enough time passes -- cheap
# (a local commit costs nothing, unlike the periodic *sandbox snapshot*
# the reliability plan explicitly rejected as too expensive) and it means
# a repeat of that exact incident recovers something instead of losing
# everything.
_UNCOMMITTED_REMINDER_THRESHOLD = 6
_UNCOMMITTED_AUTOCOMMIT_THRESHOLD = 12
_UNCOMMITTED_AUTOCOMMIT_MAX_AGE = timedelta(minutes=10)
_AUTOCOMMIT_MESSAGE = "checkpoint: automatic commit (uncommitted-work safety net)"

# D(2), claude/long-running-task-reliability-plan.md -- real history
# compaction, deferred at the time since D(1)'s output cap alone was
# expected to be enough for a 50-60 call session. Picked back up once a
# real incident (claude/Bugs/Aug22.md) made clear long sessions with a
# lot of back-and-forth troubleshooting are a real pattern worth
# defending against, not just a theoretical one. `~4 chars/token` is a
# standard rough approximation, not an exact tokenizer -- good enough to
# decide "is this session's history getting large," not used for
# anything billing-sensitive. The threshold is deliberately well below
# every provider's actual context window (100k+ for every model this
# codebase targets) so compaction is a rare, late safety net for
# genuinely long sessions, not something that fires on ordinary ones.
_COMPACTION_TOKEN_THRESHOLD = 60_000
_CHARS_PER_TOKEN_ESTIMATE = 4
_COMPACTION_SYSTEM_PROMPT = """\
You are compacting the earlier portion of a long coding-agent session's history into a compact \
summary, so the conversation can continue without resending it in full. Produce a dense, factual \
summary covering: the original task/goal, key decisions made and why, files created or modified and \
their current purpose, commands run and their outcomes (especially anything that failed and how or \
whether it was resolved), and the current state of the work. Do not call any tools. Respond with \
plain text only -- the summary itself, nothing else."""


@dataclass
class RepoContext:
    """Everything about the target repo Agent Loop needs but backend's
    `/start` payload doesn't carry -- read directly from Postgres at
    startup instead of widening that contract (see the approved plan's
    design note)."""

    repo_id: uuid.UUID
    repo_full_name: str  # "owner/name"
    default_branch: str
    installation_id: int  # GitHub's own numeric installation id
    repo_github_id: int
    # This session's own dedicated working branch, and what it was
    # branched from -- always both set at session creation now (user's
    # own call, claude/session-resume-plan.md: never commit directly to
    # an existing branch, always a fresh one). `base_branch` feeds
    # git_create_pr's `--base` (not always `default_branch` -- a session
    # can be based on any branch); `branch_name` is what a fresh start
    # creates and what a resume checks back out.
    base_branch: str
    # `str | None`, not `str`, despite every *new* session always setting
    # this now (SessionCreateRequest requires it) -- the DB column stays
    # nullable for sessions created before this feature existed, and
    # `_create_working_branch` falls back to generating one for that
    # legacy case rather than assuming it's always present.
    branch_name: str | None


class _ScopedSecrets:
    """Duck-types `SecretRepository`'s read method but opens its own
    short-lived session per call, for the same long-lived-task reason
    described in this module's docstring -- a `ToolContext` is built once
    and handed to every tool for the worker's whole lifetime, so nothing
    it holds can be a single request-scoped `AsyncSession`."""

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    async def list_names_for_repo(self, repo_id: uuid.UUID) -> list[str]:
        async with db_session_scope(self._session_factory) as db:
            return await SecretRepository(db).list_names_for_repo(repo_id)


# `_history`'s role -> the durable event type it is stored as. Tool results
# are role "user" to the model but a distinct type in the log, because a reader
# needs them folded into the tool card that requested them rather than shown as
# a chat bubble (see backend's EventRepository.list_messages).
_EVENT_TYPE_FOR_ROLE = {"user": "user_msg", "assistant": "assistant_msg"}


class SessionWorker:
    def __init__(
        self,
        session_id: uuid.UUID,
        session_factory,
        worker_id: str,
        epoch: int,
        llm: LLMPort,
        tools: ToolRegistry,
        events: EventPublisher,
        github_app: GithubApp,
        repo_context: RepoContext,
        sandbox: SandboxPort,
        installation_token: str,
        e2b_api_key: str,
        e2b_template: str,
        verification_max_attempts: int = 3,
    ) -> None:
        self.session_id = session_id
        self._session_factory = session_factory
        # Who we are, for the fencing check on every append. Not decoration:
        # if another worker takes this session over, these stop matching the
        # `sessions` row and every subsequent write is refused rather than
        # silently interleaving with the new owner's (§5.4).
        self._worker_id = worker_id
        self._epoch = epoch
        self._llm = llm
        self._tools = tools
        self._events = events
        self._github_app = github_app
        self._repo_context = repo_context
        self._sandbox = sandbox
        self._installation_token = installation_token
        self._e2b_api_key = e2b_api_key
        self._e2b_template = e2b_template
        self._github_client = GithubApiClient(
            github_app, repo_context.installation_id, repo_context.repo_github_id, installation_token
        )
        self._sandbox_recovery_attempts = 0
        # Set by `_dispatch_all` on message_user(DONE) -- the one explicit
        # signal that a session is genuinely finished, which `run()` turns into
        # the resting status the coordinator releases with.
        self._session_done = False
        self._head_commit: str | None = None
        self._verification_max_attempts = verification_max_attempts
        # Provider-reported usage only. This is deliberately session-worker
        # memory, not durable accounting: a recovery starts a fresh total.
        self._prompt_tokens = 0
        self._completion_tokens = 0
        # In-memory only, same "narrow, not worth persisting" reasoning as
        # the circuit-breaker counters below -- losing it on a
        # crash-recovery rehydrate just means the fixer gets a fresh
        # verification budget, harmless.
        self._verification_attempts = 0
        self._consecutive_tool_failures = 0
        # tool name -> recent failure timestamps, pruned to
        # _VERIFICATION_STUCK_WINDOW on every write -- see that constant's
        # comment for why this is separate from the consecutive counter above.
        self._recent_failures: dict[str, list[datetime]] = {}
        # Repo-relative paths written by our own editor tools since the
        # last commit (detected heuristically -- see _maybe_note_commit)
        # -- drives both the reminder nudge and the auto-commit checkpoint.
        # Paths, not just a count, so an auto-commit can `git add` exactly
        # what our own tools touched rather than `-A`, which could catch
        # something the model hasn't decided is safe to commit yet (e.g.
        # before .gitignore is set up).
        self._uncommitted_paths: set[str] = set()
        self._last_commit_at: datetime | None = None
        self._commit_reminder_sent = False
        # Most recent plan steps, if any -- re-injected alongside a
        # compaction summary so the plan survives even though the turns
        # that built it up don't (long-running-task-reliability-plan.md
        # item F's own stated intent for this).
        self._last_plan_steps: list[dict] | None = None
        # Plan-mode state, all three loaded from Postgres on every claim
        # (`_load_plan_state`) rather than carried in memory -- see
        # SessionRepository.get_plan_state for why that is mandatory here
        # and not merely tidy.
        self._plan_mode = False
        self._plan_phase = "researching"
        self._plans: list[dict] = []
        self._tool_calls_since_plan_update = 0
        self._plan_drift_nudge_sent = False
        self._system_prompt = build_system_prompt(
            repo_full_name=repo_context.repo_full_name,
            default_branch=repo_context.default_branch,
            repo_dir=_REPO_DIR,
        )

        # Resumed the moment a follow-up message arrives via
        # POST /internal/sessions/{id}/messages, routed to whichever
        # instance's WorkerRegistry actually holds this queue (plan §5.3).
        self.incoming: asyncio.Queue[str] = asyncio.Queue()
        self._history: list[dict] = []
        # Code graph (claude/code-graph-plan.md). Built in the background
        # right after the clone -- see `_start_code_index` for why it is
        # deliberately not awaited there. Rebuilt from scratch on a
        # crash-recovery rehydrate rather than persisted: it is derived
        # data over a checkout we still have, and rebuilding is sub-second.
        self._code_index = CodeIndexBuilder(self._sandbox, _REPO_DIR)
        self._code_index_task: asyncio.Task | None = None
        self._tool_context = self._build_tool_context()
        # {path: git status code} as of the last sync -- seeded in
        # _connect_and_clone, updated by _sync_files_from_git_status.
        # Purely an in-memory baseline for diffing against, same "narrow
        # edge case, not worth persisting" reasoning as EditorTool's undo
        # stack: losing it on a crash-recovery rehydrate just means the
        # next shell-triggered sync re-announces whatever's currently
        # dirty, which is harmless (the frontend's file_edit handling is
        # already idempotent).
        self._last_status: dict[str, str] = {}
        # Throttle state for `_maybe_extend_sandbox_timeout` -- `None`
        # until the first tool dispatch, same "narrow, in-memory-only"
        # reasoning as `_last_status` above: losing it on a crash-recovery
        # rehydrate just means the next dispatch extends immediately
        # instead of waiting out the rest of the interval, harmless.
        self._last_timeout_extend: datetime | None = None

    async def _recover_interrupted_turn(self) -> None:
        """Make a resumed session safe for the model to continue from (§7.4).

        Deliberately driven by **state, not by how we got here.** An earlier
        version ran only when the claim reported a takeover
        (`previous_status = 'running'`), which missed a case that matters: a
        worker restarted by a deploy releases its sessions explicitly, so they
        come back as `runnable` and the next claim does *not* look like a
        takeover -- even though a tool call was just as interrupted as in a
        crash. Asking the log "is anything unanswered?" is correct in both
        cases and needs no signal threaded through from the caller.

        An unanswered `tool_use` is not merely untidy: every provider rejects a
        history containing one with no matching result, so the next LLM call
        would hard-400.
        """
        async with db_session_scope(self._session_factory) as db:
            orphaned = await EventRepository(db).unmatched_tool_use_ids(self.session_id)
        if not orphaned:
            return  # a clean resume -- nothing was in flight, so say nothing

        for tool_use_id in orphaned:
            content = [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": (
                        "execution was interrupted and its outcome is unknown -- the worker running this "
                        "session was replaced mid-call. Verify the current state before assuming it "
                        "succeeded or failed."
                    ),
                    "is_error": True,
                }
            ]
            self._history.append({"role": "user", "content": content})
            await self._append_event(type="tool_result", payload=content)

        # Wording matters here. Saying only "uncommitted" would understate the
        # loss: a local commit lives in the sandbox's own `.git`, so anything
        # committed but not yet pushed is gone too.
        notice = [
            {
                "type": "text",
                "text": (
                    "[system] This session was picked up by a new worker after the previous one stopped "
                    "responding, and its sandbox was restored from the last pushed commit. Any work that "
                    "was uncommitted -- or committed but not pushed -- at that point is gone. Check the "
                    "working tree before continuing and re-do anything missing."
                ),
            }
        ]
        self._history.append({"role": "user", "content": notice})
        await self._append_event(type="user_msg", payload=notice)

    async def _is_first_run(self) -> bool:
        """Has this session's working branch ever been created?

        `base_commit` is written exactly once, by `_create_working_branch`, so
        its absence is a precise "this session has never started" signal. Using
        it rather than a parameter matters because the caller genuinely cannot
        tell any more: under the old design backend handed the first message to
        a chosen instance over RPC, so "new" and "resumed" were different code
        paths. Now every session arrives the same way -- claimed off the queue,
        with its first message already in the log -- and the only difference is
        what state it left behind.
        """
        async with db_session_scope(self._session_factory) as db:
            base_commit = await db.scalar(
                text("SELECT base_commit FROM sessions WHERE id = :session_id"), {"session_id": self.session_id}
            )
        return base_commit is None

    async def run(self) -> str:
        """Run this session until it comes to rest, returning the status the
        coordinator should release it with.

        Takes no message argument, unlike the version this replaced. Both
        `initial_message` and `resume_message` were how backend used to hand
        text to a specific worker over RPC; backend now appends to the durable
        log before marking the session `runnable`, so by the time we get here
        the message is already in the history we load. A brand-new session and
        a resumed one differ only in whether a working branch exists yet.
        """
        try:
            await self._connect_and_clone(self._installation_token)

            if await self._is_first_run():
                await self._create_working_branch()
            else:
                await self._checkout_existing_branch()

            self._start_code_index()

            self._history = await self._load_history()
            # Decides from the log whether anything was actually left in
            # flight -- correct for a crash, a deploy, and a clean resume.
            await self._recover_interrupted_turn()
            # After history is loaded: the approval signal is a user
            # message *in* that history, so the phase can only be resolved
            # once we can see it.
            await self._resolve_plan_phase()

            await self._update_status("running")
            await self._run_with_sandbox_recovery()
            return "done" if self._session_done else "idle"
        except TurnBlocked:
            # Not an error: the turn ended waiting on a human. The coordinator
            # releases the session as `blocked`, and the user's next message
            # makes it claimable again.
            await self._events.publish(self.session_id, {"type": "session_status", "status": "blocked"})
            return "blocked"
        except SessionFenced:
            # Another worker legitimately owns this session now. Stop
            # immediately and do not release -- we can no longer prove
            # ownership, so the release would be refused anyway, and the new
            # owner's state must not be stomped.
            logger.warning("session %s was fenced out from under worker %s", self.session_id, self._worker_id)
            raise
        except RecoveryExhausted as exc:
            await self._events.publish(self.session_id, {"type": "status", "text": f"session failed: {exc}"})
            return "failed" 
        except Exception as exc:  # noqa: BLE001 -- last-resort guard so one bad turn can't leave a session stuck in "running" forever
            # Deliberately not re-raised: `run()` only ever runs inside a
            # fire-and-forget `asyncio.create_task` (routers/internal.py,
            # loop/ownership.py's sweep) that nothing ever awaits or reads
            # the result of. Re-raising here doesn't inform any caller --
            # it only makes asyncio log a spurious "Task exception was
            # never retrieved" once this task is garbage collected, well
            # after the real signal (the "failed" status + event above)
            # already went out.
            logger.exception("session %s failed", self.session_id)
            await self._events.publish(self.session_id, {"type": "status", "text": f"session failed: {exc}"})
            return "failed"

    # ------------------------------------------------------------------
    # The loop itself
    # ------------------------------------------------------------------

    async def _run_with_sandbox_recovery(self) -> None:
        while True:
            try:
                await self._loop_until_done()
                return
            except SandboxUnreachableError:
                await self._recover_sandbox()
                # loop back into _loop_until_done() with the same
                # self._history -- the synthetic tool_results appended
                # below (at the point of the crash) keep it valid for the
                # next LLM call.

    async def _loop_until_done(self) -> None:
        while True:
            # Order matters: autocommit can clear _uncommitted_paths,
            # which the nudge check reads right after; compaction runs
            # last so it sees anything either of those just appended.
            await self._maybe_autocommit()
            self._maybe_nudge_commit()
            self._maybe_nudge_plan_drift()
            await self._maybe_compact_history()

            produced_turn = False
            async for event in self._llm.stream(
                self._history,
                self._visible_schemas(),
                system=self._system_prompt,
                cache_key=str(self.session_id),
            ):
                if event.text_delta:
                    await self._events.publish(self.session_id, {"type": "text_delta", "text": event.text_delta})
                    continue

                turn = event.turn_complete
                produced_turn = True
                await self._report_usage(turn.usage)
                assistant_content = turn_to_content_blocks(turn)
                self._history.append({"role": "assistant", "content": assistant_content})
                await self._append_message(role="assistant", content=assistant_content)

                if turn.stop_reason == "max_tokens":
                    # The completion hit its own output-length ceiling --
                    # almost always because a single tool call tried to
                    # generate too much content in one shot (a
                    # multi-thousand-line create_file, typically).
                    # openai_compatible.py already dropped any tool call
                    # whose arguments didn't finish streaming (unparseable
                    # JSON by construction), so `turn.tool_uses` here holds
                    # only whatever *did* complete before the cutoff, if
                    # anything. Nudge the model toward the actual fix --
                    # smaller, incremental edits, per
                    # claude/agent-experience-improvement-plan.md -- and
                    # let it retry immediately rather than either crashing
                    # (the old bug) or stalling on `_block_until_reply()`
                    # waiting for a human to do something only the model
                    # can fix.
                    self._history.append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": (
                                        "Your last response was cut off because it hit the maximum output "
                                        "length for a single reply -- this happens when a single tool call "
                                        "tries to generate too much content at once (e.g. writing a very "
                                        "large file in one create_file call). Break large content into "
                                        "smaller pieces across multiple tool calls instead: write a "
                                        "skeleton/stub first, then fill in sections incrementally with "
                                        "str_replace or insert_at_line. Continue from where you left off."
                                    ),
                                }
                            ],
                        }
                    )
                elif turn.stop_reason != "tool_use":
                    # Tells the frontend to seal the text it's been
                    # streaming (plus, below, any tool calls that follow)
                    # into one chat bubble -- not in plan §9's original
                    # event list, added because without an explicit
                    # boundary the frontend has no way to tell "still the
                    # same turn" apart from "a new one just started" from
                    # the text_delta/tool_call stream alone.
                    await self._events.publish(self.session_id, {"type": "message_complete"})
                    # A turn with no tool_use at all is the model replying
                    # in plain text instead of calling message_user --
                    # observed in practice (a real session wrapped up a
                    # commit with a plain-text summary and the session
                    # went idle without ever asking for PR sign-off, in
                    # direct violation of the system prompt's "always
                    # BLOCK before opening a PR" rule). There is no signal
                    # here that distinguishes "truly finished" from "the
                    # model forgot to call message_user" -- both look
                    # identical. Rather than trust the model to always
                    # comply and end the session outright, treat this
                    # exactly like an explicit BLOCK: wait for the user's
                    # next message instead of tearing the session down.
                    await self._block_until_reply()
                    continue  # nothing to dispatch on this turn -- already handled above

                session_done = await self._dispatch_all(turn.tool_uses)
                await self._events.publish(self.session_id, {"type": "message_complete"})
                if session_done:
                    return  # message_user(DONE) -- the only real "end the session" signal

            if not produced_turn:
                raise RuntimeError("LLM stream ended without producing a turn_complete event")

    async def _report_usage(self, usage: Usage | None) -> None:
        """Add a provider-reported turn count to this worker's live total."""
        if usage is None:
            return
        self._prompt_tokens += usage.prompt_tokens
        self._completion_tokens += usage.completion_tokens
        message = (
            f"Token usage: {self._prompt_tokens} prompt + "
            f"{self._completion_tokens} completion tokens"
        )
        logger.info("session %s: %s", self.session_id, message)
        await self._events.publish(self.session_id, {"type": "status", "kind": "usage", "text": message})

    async def _dispatch_all(self, tool_uses: list[ToolUseBlock]) -> bool:
        """Returns True if this turn's tool calls included a
        message_user(DONE) -- the one explicit signal that tells
        `_loop_until_done` to actually end the session rather than keep
        looping (see `ToolResult.done`)."""
        session_done = False
        for index, tool_use in enumerate(tool_uses):
            try:
                started_at = datetime.now(timezone.utc)
                result = await self._dispatch(tool_use)
            except SandboxUnreachableError:
                # Every tool_use in this turn needs a matching tool_result
                # before the next LLM call -- including the one that just
                # crashed and any not yet reached -- or the history is
                # invalid for the next stream() call once recovery
                # resumes it. Not specific to Anthropic: every provider
                # we support requires a complete tool_use/tool_result pairing.
                for remaining in tool_uses[index:]:
                    content = [
                        {
                            "type": "tool_result",
                            "tool_use_id": remaining.id,
                            "content": "sandbox connection was lost; it will be restarted automatically",
                            "is_error": True,
                        }
                    ]
                    self._history.append({"role": "user", "content": content})
                    # Persisted, not just appended in memory: the log has to
                    # stay a faithful replay of `_history`, or a later
                    # rehydrate rebuilds a conversation with an unanswered
                    # tool_use in it and the next LLM call hard-400s.
                    await self._append_event(
                        type="tool_result", payload=content, tool_name=remaining.name
                    )
                raise

            self._history.append(result.as_tool_result_message())
            await self._append_event(
                type="tool_result",
                payload=result.as_tool_result_message()["content"],
                tool_name=tool_use.name,
                started_at=started_at,
                finished_at=datetime.now(timezone.utc),
                # NFR-15 wants the *untruncated* output kept; `result.content`
                # is the head+tail-truncated string the model saw. Only store
                # the full version when it actually differs.
                full_output=(
                    str(result.output.get("content"))
                    if result.output and str(result.output.get("content", "")) != result.content
                    else None
                ),
            )
            if result.done:
                session_done = True
                self._session_done = True
            if result.blocked and not session_done:
                # Every remaining tool_use in this turn still needs a
                # matching tool_result before the next LLM call (same
                # provider requirement as the SandboxUnreachableError
                # branch above) -- but they must NOT actually run first:
                # a block (explicit message_user(BLOCK), or the circuit
                # breaker) means "pause before doing more," and running
                # the rest of the batch anyway would defeat that.
                #
                # This used to just call _block_until_reply() and keep
                # looping -- which appends the user's reply directly into
                # `self._history` (see that method) *before* the loop's
                # next iterations appended their own tool_results,
                # interleaving a plain user text message in the middle of
                # one turn's tool_results. Every provider requires those
                # contiguous, so any real trip on a non-final tool_use in
                # a multi-tool-use turn produced an invalid history and
                # crashed the *next* LLM call with a real 400 -- confirmed
                # live, not theoretical, the same day the circuit breaker
                # started being able to trip mid-batch instead of only ever
                # on a turn's last call (`claude/Bugs/Aug23.md`).
                for remaining in tool_uses[index + 1 :]:
                    self._history.append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": remaining.id,
                                    "content": "not executed -- the session paused before this tool ran",
                                    "is_error": True,
                                }
                            ],
                        }
                    )
                await self._block_until_reply()
                return session_done
        return session_done

    async def _dispatch(self, tool_use: ToolUseBlock) -> ToolResult:
        # Before the tool_call row exists, so a failure here (sandbox
        # genuinely gone) is handled by _dispatch_all's existing
        # SandboxUnreachableError handling exactly like any other failed
        # sandbox call mid-turn -- no separate error path needed.
        await self._maybe_extend_sandbox_timeout()

        # No `pending` row is written before the call any more. "What was in
        # flight when we died" is now *derivable* -- a `tool_use` block with no
        # matching `tool_result` in the log -- so recording it separately would
        # be storing what we can already answer (see
        # `EventRepository.unmatched_tool_use_ids`).
        await self._events.publish(
            self.session_id,
            {
                "type": "tool_call",
                "id": tool_use.id,
                "tool": tool_use.name,
                "status": "running",
                "summary": _summarize(tool_use.input),
            },
        )

        if self._plan_gate_active and tool_use.name not in _PLANNING_TOOL_NAMES:
            # Defence in depth. `_visible_schemas` already withholds these,
            # so reaching here means the model invented a tool name it was
            # never offered. Returned as an ordinary tool error so it
            # self-corrects, exactly like ToolRegistry's unknown-tool path.
            result = ToolResult(
                tool_use_id=tool_use.id,
                content=(
                    f"{tool_use.name} is not available yet: this session is in plan mode and your plan "
                    "has not been approved. Research with the read-only tools, then call propose_plan."
                ),
                is_error=True,
            )
            await self._events.publish(
                self.session_id,
                {
                    "type": "tool_call",
                    "id": tool_use.id,
                    "tool": tool_use.name,
                    "status": "error",
                    "summary": result.content[:200],
                },
            )
            return result

        try:
            if tool_use.name == "git_create_pr":
                # Verification gate (claude/verification-gate-plan.md):
                # every git_create_pr call routes through the independent
                # verifier first, unconditionally -- see
                # _run_verification_gate. This is the one tool the
                # registry's uniform dispatch doesn't reach directly.
                result = await self._run_verification_gate(tool_use.id, tool_use.input)
            else:
                result = await self._tools.dispatch(tool_use.id, tool_use.name, tool_use.input, self._tool_context)
        except SandboxUnreachableError:
            # Persistence is `_dispatch_all`'s job, including for this path --
            # it already synthesises the tool_results the next LLM call needs
            # for every unreached tool_use, and writing them in one place is
            # what keeps the log and `_history` in lockstep by construction.
            raise
        except Exception as exc:  # noqa: BLE001 -- a bug in one tool shouldn't kill the whole session
            result = ToolResult(tool_use_id=tool_use.id, content=f"tool error: {exc}", is_error=True)

        breaker_reason: str | None = None
        if result.is_error:
            self._consecutive_tool_failures += 1
            if self._consecutive_tool_failures >= _MAX_CONSECUTIVE_TOOL_FAILURES:
                breaker_reason = f"{_MAX_CONSECUTIVE_TOOL_FAILURES} tool calls in a row have failed"

            # Time-windowed, per-tool-name failure tracking -- catches the
            # shape the consecutive counter above structurally can't: a
            # verification step (a migration, a test run) failing
            # repeatedly with *unrelated, successful* tool calls
            # interleaved between attempts (file edits, status checks),
            # each of which resets the counter above to zero even though
            # the actual verification is stuck the whole time. Confirmed
            # as a real gap, not theoretical -- claude/Bugs/Aug22.md.
            now = datetime.now(timezone.utc)
            cutoff = now - _VERIFICATION_STUCK_WINDOW
            window = [t for t in self._recent_failures.get(tool_use.name, []) if t >= cutoff]
            window.append(now)
            self._recent_failures[tool_use.name] = window
            if breaker_reason is None and len(window) >= _VERIFICATION_STUCK_MAX_FAILURES:
                stuck_minutes = int(_VERIFICATION_STUCK_WINDOW.total_seconds() // 60)
                breaker_reason = (
                    f"{tool_use.name} has failed {_VERIFICATION_STUCK_MAX_FAILURES} times in the last "
                    f"{stuck_minutes} minutes, even though not every attempt was consecutive"
                )
        else:
            self._consecutive_tool_failures = 0

        if breaker_reason is not None:
            # Item E's circuit breaker -- reset both trackers immediately
            # so the user's reply gets a fresh budget rather than tripping
            # again on the very next failure. Reusing `blocked=True` (the
            # exact mechanism message_user(BLOCK) uses) rather than
            # inventing a second way to pause the loop -- _dispatch_all
            # already knows how to wait on this.
            self._consecutive_tool_failures = 0
            self._recent_failures[tool_use.name] = []
            result = ToolResult(
                tool_use_id=tool_use.id,
                content=(
                    f"{result.content}\n\n"
                    f"[circuit breaker] {breaker_reason}. Stopping here instead of continuing to retry -- "
                    "explain to the user what's been failing and what you think is going on before trying "
                    "anything else."
                ),
                is_error=True,
                blocked=True,
            )
            await self._events.publish(
                self.session_id,
                {"type": "status", "text": f"paused: {breaker_reason}"},
            )

        await self._events.publish(
            self.session_id,
            {
                "type": "tool_call",
                "id": tool_use.id,
                "tool": tool_use.name,
                "status": "error" if result.is_error else "success",
                "summary": result.content[:200],
            },
        )

        if not result.is_error and tool_use.name in _FILE_WRITE_TOOLS and result.output and "path" in result.output:
            # Deliberately no diff here -- the frontend pulls
            # GET .../files/diff only for whichever file it currently has
            # open (claude/live-workspace-view-plan.md §3.1/§6).
            await self._events.publish(
                self.session_id,
                {"type": "file_edit", "path": result.output["path"], "tool": tool_use.name},
            )
            # Uncommitted-work tracking (claude/Bugs/Aug22.md) -- see
            # _maybe_nudge_commit/_maybe_autocommit below for what reads this.
            self._uncommitted_paths.add(result.output["path"])
            self._commit_reminder_sent = False
            # Keep the code graph honest about the file we just changed.
            # A stale graph is worse than none -- it points confidently at
            # a symbol that moved -- and re-parsing one file is
            # sub-millisecond, so this is done eagerly rather than batched.
            await self._code_index.refresh_paths([result.output["path"]])

        if not result.is_error and tool_use.name == "shell_exec" and "git commit" in tool_use.input.get("command", ""):
            # Heuristic, not a structured signal -- there's no dedicated
            # commit tool, commits happen via an arbitrary shell command
            # like every other git operation. Good enough: false negatives
            # (an unusual commit invocation this doesn't match) just mean
            # the reminder/autocommit fire a bit early, never destructively.
            self._uncommitted_paths.clear()
            self._last_commit_at = datetime.now(timezone.utc)
            self._commit_reminder_sent = False
            # Push the model's own commits too, not just the safety-net ones:
            # a commit the model made deliberately is exactly the work most
            # worth not losing.
            await self._push_checkpoint()

        # Plan bookkeeping. Reads the *tool's own normalized output*
        # rather than the raw model input, so what gets persisted is the
        # validated, id-stamped plan the user is shown -- not whatever
        # shape the model happened to send.
        if not result.is_error and tool_use.name in ("update_plan", "propose_plan") and result.output:
            steps = result.output.get("steps") or []
            if tool_use.name == "propose_plan":
                await self._record_proposed_plan(steps, str(result.output.get("summary") or ""))
            else:
                await self._record_plan_progress(steps)
            self._tool_calls_since_plan_update = 0
            self._plan_drift_nudge_sent = False
        else:
            self._tool_calls_since_plan_update += 1

        if tool_use.name in _SHELL_SYNC_TOOLS:
            # Not gated on `result.is_error` on purpose -- a command can
            # exit non-zero and still have written real files before
            # failing (e.g. `npm install && npm run build` where install
            # succeeded), and those changes are just as real as a
            # successful command's.
            await self._sync_files_from_git_status(tool_use.name)

        return result

    async def _run_verification_gate(self, tool_use_id: str, input: dict) -> ToolResult:
        """Intercepts every git_create_pr call (see _dispatch) -- runs the
        independent verifier agent (app/verification/verifier.py) first
        and only actually calls GitCreatePrTool.execute if it passes.
        Unconditional, no config flag: this always runs once
        git_create_pr is called. See claude/verification-gate-plan.md.

        Bounded retries, then a human checkpoint on the last one -- reuses
        the exact `blocked=True` mechanism the circuit breaker above
        already uses (comment at line ~561) rather than inventing a
        second way to pause the loop."""
        self._verification_attempts += 1
        issue_text = _first_user_text(self._history) or "(no initial instruction text found in history)"

        result = await run_verifier(
            self._llm,
            self._sandbox,
            self._tool_context,
            issue_text,
            report_usage=self._report_usage,
            # Without this the verifier has no baseline to compare against
            # and the whole feature is inert -- see
            # claude/verification-baseline-plan.md.
            base_commit=await self._load_base_commit(),
        )

        if result.passed:
            pr_input = {
                **input,
                "body": (
                    f"{input.get('body', '')}\n\n"
                    "## Verification\n"
                    "An independent verifier agent (fresh context, no memory of writing this fix, "
                    "restricted to read/run-only tools) confirmed it before this PR opened.\n"
                    f"- Tests run: {result.tests_run}\n"
                    f"- {result.summary}\n"
                    f"{_baseline_note(result)}\n"
                    f"<details><summary>Evidence</summary>\n\n```\n{result.evidence}\n```\n</details>"
                ),
            }
            self._verification_attempts = 0
            return await GitCreatePrTool().execute(tool_use_id, pr_input, self._tool_context)

        if result.unverifiable:
            # The suite cannot run in this sandbox at all (GPU, model
            # weights, paid API keys...). Refusing would block a correct
            # change forever -- every retry hits the same wall -- and
            # passing it would claim a test run that never happened. So the
            # PR opens, but as a *draft*, saying plainly that it is
            # unverified. A human merging it has to un-draft it first, which
            # is exactly the moment they should be reading that note.
            pr_input = {
                **input,
                "draft": True,
                "body": (
                    f"{input.get('body', '')}\n\n"
                    "## Verification: not run\n"
                    "**This PR is unverified.** The test suite could not run in the agent's sandbox, so "
                    "it was opened as a draft. Run the tests yourself before merging.\n"
                    f"- Blocker: {result.blocker}\n"
                    f"- Attempted: {result.tests_run}\n"
                    f"- Checked instead: {result.summary}\n"
                    f"<details><summary>Evidence</summary>\n\n```\n{result.evidence}\n```\n</details>"
                ),
            }
            self._verification_attempts = 0
            opened = await GitCreatePrTool().execute(tool_use_id, pr_input, self._tool_context)
            if opened.is_error:
                return opened
            return replace(
                opened,
                content=(
                    f"{opened.content} (as a DRAFT: the test suite could not run in this sandbox -- "
                    f"{result.blocker}). Tell the user it is unverified and that they need to run the "
                    "tests themselves before merging."
                ),
            )

        if self._verification_attempts < self._verification_max_attempts:
            return ToolResult(
                tool_use_id=tool_use_id,
                content=(
                    f"Verification failed (attempt {self._verification_attempts}/"
                    f"{self._verification_max_attempts}): {result.summary}\n\n{result.evidence}\n\n"
                    "Fix the issue and try again before calling git_create_pr."
                ),
                is_error=True,
            )

        # Attempts exhausted -- reset now so a fresh budget is available
        # once the human replies, same reasoning as the circuit breaker's
        # own reset-on-trip.
        self._verification_attempts = 0
        return ToolResult(
            tool_use_id=tool_use_id,
            content=(
                f"Verification failed after {self._verification_max_attempts} attempts: {result.summary}\n\n"
                f"{result.evidence}\n\nStopping here instead of opening a PR -- explain to the user what's "
                "been failing and ask how they'd like to proceed."
            ),
            is_error=True,
            blocked=True,
        )

    async def _git_status_snapshot(self) -> dict[str, str]:
        """`git status --porcelain --untracked-files=all`, parsed into
        {path: status_code} -- the detection mechanism for the live-sync
        gap a raw filesystem watch would otherwise be needed for
        (claude/live-workspace-v2.md §3). git already gives us exactly
        the added/modified/deleted/untracked paths, respecting
        .gitignore, in one cheap call -- no watcher, no reinventing the
        filtering git already does."""
        result = await self._sandbox.run_command(
            "git status --porcelain --untracked-files=all", cwd=_REPO_DIR
        )
        snapshot: dict[str, str] = {}
        for line in result.stdout.splitlines():
            if len(line) < 4:
                continue
            code, rest = line[:2], line[3:]
            if " -> " in rest:
                # A detected rename -- modeled as the old path
                # disappearing and the new one appearing, rather than
                # inventing a third SSE event type just for this.
                old_path, new_path = rest.split(" -> ", 1)
                snapshot[old_path] = "D "
                snapshot[new_path] = "A "
            else:
                snapshot[rest] = code
        return snapshot

    async def _sync_files_from_git_status(self, tool_name: str) -> None:
        """Diffs a fresh git-status snapshot against `self._last_status`
        and publishes exactly the paths that actually changed since the
        last check -- new/modified paths as the existing `file_edit`
        event (the frontend's tree-append and open-file-refresh logic
        already handle that shape, no frontend change needed for this
        half), deleted paths as a new `file_removed` event. Paths that
        merely stopped being dirty (e.g. committed) are correctly not
        reported at all -- they were never a gap, the tree already has
        them from the initial `git ls-files` population."""
        try:
            snapshot = await self._git_status_snapshot()
        except SandboxUnreachableError:
            raise
        except Exception:  # noqa: BLE001 -- best-effort sync, never worth failing the turn over
            logger.warning("session %s: git status sync failed, skipping", self.session_id, exc_info=True)
            return

        changed: list[str] = []
        for path, code in snapshot.items():
            if self._last_status.get(path) == code:
                continue  # unchanged since the last check
            if "D" in code:
                await self._events.publish(self.session_id, {"type": "file_removed", "path": path})
            else:
                await self._events.publish(
                    self.session_id, {"type": "file_edit", "path": path, "tool": tool_name}
                )
                changed.append(path)
        self._last_status = snapshot
        # The code graph rides this same signal -- see
        # `_refresh_code_index_from_status` for why it has to.
        await self._refresh_code_index_from_status(changed)

    # ------------------------------------------------------------------
    # Sandbox lifecycle
    # ------------------------------------------------------------------

    async def _connect_and_clone(self, installation_token: str) -> None:
        """FR-14, satisfied more strongly than the literal "clone with a
        token embedded in the URL, then scrub .git/config" description:
        instead, authenticate once via `gh auth login` (which stores the
        token in gh's own config, entirely outside the repo) and
        `gh auth setup-git` (which makes git delegate to that same stored
        credential) -- so the token never touches `.git/config`, or any
        file inside the cloned repo, at any point. This also solves a
        problem the literal clone-then-scrub description leaves open:
        `git push` and `gh pr create`, called much later in the session,
        need to authenticate too, and this is what lets them reuse the
        exact same credential context the clone used (plan §6.4)."""
        await self._events.publish(self.session_id, {"type": "status", "text": "preparing sandbox..."})
        await self._ensure_gh_cli()
        await self._authenticate_gh(installation_token)

        # Idempotent on purpose: this runs on every call path, including
        # a crash-recovery rehydrate that reconnects to a sandbox that's
        # actually still alive (only Agent Loop's own process died, not
        # the sandbox itself -- E2B sandboxes outlive the process driving
        # them) and already has the repo cloned from before the crash.
        # Re-running `git clone` into that directory would just fail.
        if await self._sandbox.file_exists(f"{_REPO_DIR}/.git"):
            await self._events.publish(self.session_id, {"type": "status", "text": "reconnecting to existing checkout..."})
            self._last_status = await self._git_status_snapshot()
            await self._ensure_uv_if_used()
            return

        await self._events.publish(self.session_id, {"type": "status", "text": "cloning repository..."})
        clone_url = f"https://github.com/{self._repo_context.repo_full_name}.git"
        clone = await self._sandbox.run_command(
            f"git clone {shlex.quote(clone_url)} {shlex.quote(_REPO_DIR)}", timeout=180
        )
        if clone.exit_code != 0:
            raise RuntimeError(f"git clone failed: {clone.stderr}")

        await self._sandbox.run_command(
            f"git -C {shlex.quote(_REPO_DIR)} config user.email 'agent@cloudagent.dev' && "
            f"git -C {shlex.quote(_REPO_DIR)} config user.name 'CloudAgent'",
            timeout=10,
        )
        # Baseline for the git-status-diff sync (§ above) -- a fresh
        # clone is always clean, but seeding explicitly rather than
        # assuming `{}` keeps this correct if that ever stops being true
        # (e.g. a template repo with a dirty starting state).
        self._last_status = await self._git_status_snapshot()
        await self._ensure_uv_if_used()

    async def _ensure_uv_if_used(self) -> None:
        """Install `uv` when the repo is managed by it (claude/Bugs/bug.md #14).

        The sandbox is E2B's stock `base` template: Python, but no `uv`. A uv
        project's suite generally only runs through it (this repo's own
        `test.sh` is `uv run --directory <pkg> pytest`), so without it the
        agent was reduced to `python -m compileall` -- a syntax check reported
        as verification. Gated on a committed `uv.lock` so every other repo
        pays nothing, and best-effort: a failed install leaves the session
        exactly as capable as before, and `run_test_suite` says loudly when a
        runner is missing rather than letting the model quietly substitute
        something weaker."""
        lockfiles = await self._sandbox.run_command("git ls-files -- '*uv.lock'", cwd=_REPO_DIR, timeout=10)
        if not lockfiles.stdout.strip():
            return
        if (await self._sandbox.run_command("command -v uv", timeout=10)).exit_code == 0:
            return
        await self._events.publish(self.session_id, {"type": "status", "text": "installing uv..."})
        # /usr/local/bin rather than the installer's default ~/.local/bin,
        # which is not on PATH for non-login commands.
        result = await self._sandbox.run_command(
            "curl -LsSf https://astral.sh/uv/install.sh | "
            "sudo env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh",
            timeout=120,
        )
        if result.exit_code != 0:
            logger.warning("session %s: uv install failed: %s", self.session_id, result.stderr[-500:])

    async def _ensure_gh_cli(self) -> None:
        check = await self._sandbox.run_command("command -v gh", timeout=10)
        if check.exit_code == 0:
            return
        await self._events.publish(self.session_id, {"type": "status", "text": "installing gh CLI..."})
        install_cmd = (
            "(type -p wget >/dev/null || (sudo apt-get update && sudo apt-get install -y wget)) && "
            "sudo mkdir -p -m 755 /etc/apt/keyrings && wget -nv -O /tmp/githubcli-archive-keyring.gpg "
            "https://cli.github.com/packages/githubcli-archive-keyring.gpg && "
            "sudo cp /tmp/githubcli-archive-keyring.gpg /etc/apt/keyrings/githubcli-archive-keyring.gpg && "
            "sudo chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg && "
            'echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] '
            'https://cli.github.com/packages stable main" | sudo tee /etc/apt/sources.list.d/github-cli.list > /dev/null && '
            "sudo apt-get update && sudo apt-get install -y gh"
        )
        result = await self._sandbox.run_command(install_cmd, timeout=120)
        if result.exit_code != 0:
            raise RuntimeError(f"failed to install gh CLI: {result.stderr}")

    async def _authenticate_gh(self, installation_token: str) -> None:
        """Extracted out of `_connect_and_clone` so the resume-from-pause
        path (`_resume_sandbox`) can redo this without duplicating the
        shell command -- a freshly-minted token is required there too,
        for the same reason (plan §A: the token embedded at clone time
        has only a ~1hr TTL and a pause can outlast that easily)."""
        auth = await self._sandbox.run_command(
            f"echo {shlex.quote(installation_token)} | gh auth login --with-token && gh auth setup-git", timeout=30
        )
        if auth.exit_code != 0:
            raise RuntimeError(f"gh auth failed: {auth.stderr}")

    async def _create_working_branch(self) -> None:
        """Fresh `/start` only (`claude/session-resume-plan.md`): the repo
        clone above already checked out the repo's own default branch, so
        get onto `base_branch` first if that's a different branch, then
        create and switch to this session's own dedicated branch. Every
        session always gets one -- the user's own call, made explicitly
        so a session can never end up committing straight to an existing
        branch, base included."""
        base = self._repo_context.base_branch
        if base != self._repo_context.default_branch:
            checkout = await self._sandbox.run_command(
                f"git -C {shlex.quote(_REPO_DIR)} checkout {shlex.quote(base)}", timeout=30
            )
            if checkout.exit_code != 0:
                raise RuntimeError(f"failed to checkout base branch {base!r}: {checkout.stderr}")

        # `branch_name` is `str | None` on RepoContext only for sessions
        # created before this feature existed (SessionCreateRequest has
        # required it ever since) -- fall back to generating one rather
        # than crashing on that legacy case.
        branch = self._repo_context.branch_name or f"cloudagent/{self.session_id}"
        create = await self._sandbox.run_command(
            f"git -C {shlex.quote(_REPO_DIR)} checkout -b {shlex.quote(branch)}", timeout=30
        )
        if create.exit_code != 0:
            raise RuntimeError(f"failed to create working branch {branch!r}: {create.stderr}")

        # What this branch was cut from, recorded once. Lets the cumulative
        # diff be computed against the git host rather than the sandbox, so
        # the workspace view survives the sandbox that produced it.
        base_sha = await self._sandbox.run_command(
            f"git -C {shlex.quote(_REPO_DIR)} rev-parse HEAD", timeout=30
        )
        if base_sha.exit_code == 0:
            async with db_session_scope(self._session_factory) as db:
                await CoordinationRepository(db).record_base_commit(
                    self.session_id, self._worker_id, self._epoch, base_commit=base_sha.stdout.strip()
                )

    async def _checkout_existing_branch(self) -> None:
        """Shared by crash recovery (`_recover_sandbox`) and a genuine
        cold-start resume/rehydrate (`run`, `initial_message=None`) --
        both need the same thing: get back onto this session's own
        branch, which was already created by `_create_working_branch` at
        session start and must still exist (it's real work committed to a
        real branch, not something that can be recreated from nothing).
        A session with no `branch_name` at all (never got past creation,
        or predates this feature) has nothing to check out -- stay on
        whatever the clone above left it on."""
        if self._repo_context.branch_name:
            await self._sandbox.run_command(
                f"git -C {shlex.quote(_REPO_DIR)} checkout {shlex.quote(self._repo_context.branch_name)}", timeout=30
            )

    # ------------------------------------------------------------------
    # Idle/blocked pause-resume (claude/long-running-task-reliability-plan.md
    # §A) -- deliberately separate from sandbox-crash recovery below:
    # "died" and "idle" aren't the same problem, and this half stays in
    # scope while checkpoint-based crash recovery stays parked.
    # ------------------------------------------------------------------

    async def _block_until_reply(self) -> None:
        """Shared by both places that wait on `self.incoming` -- an
        explicit `message_user(BLOCK)`, and a turn that ended in plain
        text with no tool call (treated the same as BLOCK, see
        `_loop_until_done`). Pauses the sandbox (stops compute billing)
        for as long as the wait actually takes, instead of today's prior
        behavior of leaving it running the whole time."""
        await self._pause_sandbox()
        # Release rather than wait (claude/NewArchitecture.md §5.5). This used
        # to block on `self.incoming` -- an in-memory queue fed by an HTTP push
        # routed to this specific process -- which pinned a worker slot and a
        # live sandbox for as long as the human took to answer, and made the
        # reply undeliverable if this process died in the meantime.
        #
        # Now the turn simply ends. Backend appends the user's reply to the log
        # and flips the session back to `runnable`; whichever worker claims it
        # next reloads history and carries on. Nothing has to find us.
        raise TurnBlocked

    async def _pause_sandbox(self) -> None:
        try:
            await self._sandbox.pause()
        except SandboxUnreachableError:
            # Best-effort: pausing is a cost optimization, not required
            # for correctness -- if the sandbox is already unreachable,
            # resume will discover that itself and fall through to full
            # crash recovery anyway. Don't fail a session just because it
            # couldn't be paused.
            logger.warning("session %s: pause failed, continuing unpaused", self.session_id, exc_info=True)
            return
        async with db_session_scope(self._session_factory) as db:
            await SandboxRepository(db).update_status_by_e2b_id(
                self._sandbox.sandbox_id,
                status="paused",
                expires_at=datetime.now(timezone.utc) + _PAUSED_SANDBOX_RETENTION,
            )
        await self._events.publish(
            self.session_id, {"type": "status", "text": "sandbox paused while waiting for your reply"}
        )

    async def _resume_sandbox(self) -> None:
        """Reconnecting via the same `sandbox_id` auto-resumes a paused
        sandbox (verified against the installed SDK: `connect()`'s own
        docstring -- "If the sandbox is paused, it will be automatically
        resumed"). Raises `SandboxUnreachableError` on failure, same as
        any other sandbox call -- deliberately left uncaught here so it
        propagates out of `_loop_until_done` to `_run_with_sandbox_recovery`,
        which already knows how to fall back to full crash recovery; no
        separate error path needed for "resume specifically failed"."""
        sandbox_id = self._sandbox.sandbox_id
        self._sandbox = await E2BSandbox.connect(sandbox_id, self._e2b_api_key)
        self._code_index.rebind_sandbox(self._sandbox)
        self._tool_context = self._build_tool_context()

        fresh_token = await self._github_app.mint_installation_token(
            self._repo_context.installation_id, repository_ids=[self._repo_context.repo_github_id]
        )
        await self._authenticate_gh(fresh_token)

        async with db_session_scope(self._session_factory) as db:
            await SandboxRepository(db).update_status_by_e2b_id(
                sandbox_id,
                status="running",
                # Not `None` -- a resumed sandbox still needs a real
                # forward-looking safety-net ceiling for the sweep job to
                # fall back on if this session later stalls without ever
                # pausing again (worker crash, stuck loop). Restored here
                # and then kept sliding forward by
                # `_maybe_extend_sandbox_timeout` below, same shape as the
                # ceiling every sandbox gets at creation
                # (`sandbox_orchestrator.py`'s `_SANDBOX_MAX_LIFETIME`).
                expires_at=datetime.now(timezone.utc) + _ORPHAN_SAFETY_NET_WINDOW,
                token_expires_at=datetime.now(timezone.utc) + _INSTALLATION_TOKEN_TTL,
            )
        await self._events.publish(self.session_id, {"type": "status", "text": "resuming..."})

    async def _maybe_extend_sandbox_timeout(self) -> None:
        """Called on every tool dispatch (`_dispatch`) -- throttled so an
        actively-working session doesn't pay an E2B API round-trip (and a
        DB write) on every single tool call, only roughly once per
        `_TIMEOUT_EXTEND_INTERVAL`. Independent of pause/resume above:
        this is what keeps an *actively working* session's timeout
        sliding forward, since pausing doesn't help while real work is
        happening.

        Also pushes `Sandbox.expires_at` forward in the same call --
        without this, the sweep job's safety-net ceiling would go stale
        the moment a long session outlives it, since nothing else in an
        actively-running session ever touches that column. This is what
        lets the same sweep query safely reap both a genuinely orphaned
        sandbox (this stops being called at all, so expires_at is never
        pushed forward again) and a genuinely idle paused one, without
        ever catching a session that's actually still being worked on."""
        now = datetime.now(timezone.utc)
        if self._last_timeout_extend is not None and now - self._last_timeout_extend < _TIMEOUT_EXTEND_INTERVAL:
            return
        await self._sandbox.set_timeout(_ACTIVE_SANDBOX_TIMEOUT_SECONDS)
        async with db_session_scope(self._session_factory) as db:
            await SandboxRepository(db).update_status_by_e2b_id(
                self._sandbox.sandbox_id, status="running", expires_at=now + _ORPHAN_SAFETY_NET_WINDOW
            )
        self._last_timeout_extend = now

    def _maybe_nudge_commit(self) -> None:
        """A soft nudge, not an action -- injects a plain reminder into
        history so the model itself commits, rather than us deciding what
        to commit on its behalf. Fires once per uncommitted streak
        (`_commit_reminder_sent` guards repeats -- reset the moment
        anything clears `_uncommitted_paths`), not on every single turn
        once past the threshold, so it reads as one nudge, not nagging."""
        if self._commit_reminder_sent or len(self._uncommitted_paths) < _UNCOMMITTED_REMINDER_THRESHOLD:
            return
        self._commit_reminder_sent = True
        self._history.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"You have {len(self._uncommitted_paths)} uncommitted file edits and haven't "
                            "committed in a while. Commit now, as a logical checkpoint -- especially before "
                            "rerunning anything that has already timed out once. An uncommitted edit is lost "
                            "for good if the sandbox is ever lost too."
                        ),
                    }
                ],
            }
        )

    async def _maybe_autocommit(self) -> None:
        """The actual safety net behind the nudge above, for when it's
        ignored (exactly what happened in the incident this exists for --
        the model kept troubleshooting instead of committing). `git add`
        targets only the specific paths our own editor tools wrote, never
        `-A` -- an automatic commit shouldn't be the thing that first
        decides node_modules/a stray .env is safe to stage; it should only
        ever capture what the model already explicitly wrote through a
        tool we tracked. Commits locally only -- never pushes; that stays
        the model's own explicit decision, same as it always has."""
        if not self._uncommitted_paths:
            return
        now = datetime.now(timezone.utc)
        age = now - self._last_commit_at if self._last_commit_at else None
        over_count = len(self._uncommitted_paths) >= _UNCOMMITTED_AUTOCOMMIT_THRESHOLD
        over_age = age is not None and age >= _UNCOMMITTED_AUTOCOMMIT_MAX_AGE
        if not (over_count or over_age):
            return

        paths = sorted(self._uncommitted_paths)
        quoted_paths = " ".join(shlex.quote(p) for p in paths)
        command = f"git add -- {quoted_paths} && git commit -m {shlex.quote(_AUTOCOMMIT_MESSAGE)}"
        try:
            await self._sandbox.run_command(command, cwd=_REPO_DIR, timeout=30)
        except SandboxUnreachableError:
            # Nothing to checkpoint if the sandbox is already gone --
            # _run_with_sandbox_recovery's own handling takes over from here.
            return
        logger.info("session %s: auto-committed %d uncommitted path(s) as a checkpoint", self.session_id, len(paths))
        self._uncommitted_paths.clear()
        self._last_commit_at = now
        self._commit_reminder_sent = False
        # The commit is only half of it -- see `_push_checkpoint`.
        await self._push_checkpoint()

    async def _push_checkpoint(self) -> None:
        """Push this session's branch to the remote and record the SHA.

        A local commit is **not** a checkpoint. It lives in `/repo/.git` inside
        the sandbox, so an OOM kill takes it with the working tree -- which
        meant, before this, that a rebuilt sandbox cloned a branch with *none*
        of the session's work on it while the event log confidently described
        files that no longer existed.

        Safe to do automatically because this is the session's *own* branch
        (`_create_working_branch`), which exists only for this session, is
        watched by nobody, and is what a PR is opened from later. Nothing lands
        on the base branch, no PR opens, no webhook fires -- this is the git
        remote used as durable storage, not publishing.

        Deliberately never raises. A safeguard that can fail the turn it is
        protecting is worse than no safeguard: a transient network blip would
        become a session failure. A missed push just means the next commit
        pushes both, and the checkpoint is one turn staler in the meantime.
        """
        branch = self._repo_context.branch_name
        if not branch:
            return
        try:
            pushed = await self._sandbox.run_command(
                f"git -C {shlex.quote(_REPO_DIR)} push -u origin {shlex.quote(branch)}", timeout=60
            )
            if pushed.exit_code != 0:
                logger.warning(
                    "session %s: checkpoint push failed (exit %s): %s",
                    self.session_id,
                    pushed.exit_code,
                    pushed.stderr[:300],
                )
                return
            head = await self._sandbox.run_command(
                f"git -C {shlex.quote(_REPO_DIR)} rev-parse HEAD", timeout=30
            )
            if head.exit_code != 0:
                return
            sha = head.stdout.strip()
        except SandboxUnreachableError:
            # The sandbox died mid-checkpoint. `_run_with_sandbox_recovery`
            # owns this from here; there is nothing to record.
            return
        except Exception:
            logger.exception("session %s: checkpoint push failed", self.session_id)
            return

        async with db_session_scope(self._session_factory) as db:
            await CoordinationRepository(db).record_checkpoint(
                self.session_id, self._worker_id, self._epoch, head_commit=sha
            )
        self._head_commit = sha
        logger.info("session %s: checkpoint pushed at %s", self.session_id, sha[:8])

    async def _maybe_compact_history(self) -> None:
        """D(2), claude/long-running-task-reliability-plan.md -- summarize
        older history into a compact digest once it grows large, so a
        long session doesn't keep resending an ever-growing transcript in
        full on every turn. Deliberately conservative about where it's
        safe to cut: every provider requires an assistant turn's
        `tool_use` blocks to be immediately followed by their matching
        `tool_result`s, so the cut point must land exactly at the start of
        an assistant message -- anywhere else risks splitting that
        pairing and getting a flat 400 from the provider on the next call.
        The very first message (the original task) is never touched."""
        if _estimate_tokens(self._history) < _COMPACTION_TOKEN_THRESHOLD:
            return
        if len(self._history) < 6:
            return  # nothing meaningfully large to compact yet

        cut_index = len(self._history) // 2
        while cut_index < len(self._history) and self._history[cut_index]["role"] != "assistant":
            cut_index += 1
        if cut_index >= len(self._history) - 1:
            return  # no safe cut point with anything meaningful left after it

        older = self._history[1 : cut_index]
        if not older:
            return

        try:
            summary_text = await self._summarize_history(older)
        except Exception:  # noqa: BLE001 -- compaction is an optimization; never let it fail the session
            logger.exception("session %s: history compaction failed, continuing uncompacted", self.session_id)
            return

        plan_note = ""
        if self._last_plan_steps:
            steps_desc = "; ".join(f"[{s['status']}] {s['text']}" for s in self._last_plan_steps)
            plan_note = f"\n\nCurrent plan (most recent update_plan call): {steps_desc}"

        compacted_message = {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        f"[Earlier conversation summary -- {len(older)} messages compacted to save context]\n"
                        f"{summary_text}{plan_note}"
                    ),
                }
            ],
        }
        compacted_count = len(older)
        self._history = [self._history[0], compacted_message, *self._history[cut_index:]]
        logger.info("session %s: compacted %d messages into a summary", self.session_id, compacted_count)

    async def _summarize_history(self, messages: list[dict]) -> str:
        summary = ""
        async for event in self._llm.stream(messages, tools=[], system=_COMPACTION_SYSTEM_PROMPT):
            if event.turn_complete:
                await self._report_usage(event.turn_complete.usage)
                summary = event.turn_complete.text.strip()
        return summary or "(summary generation produced no text)"

    async def _recover_sandbox(self) -> None:
        """Plan §5.5: the sandbox itself (not Agent Loop's process) is
        gone. Provision a fresh one, re-clone, check out the last
        *pushed* branch if there is one -- anything uncommitted since
        then is genuinely lost, a deliberate v1 limit, not an oversight."""
        self._sandbox_recovery_attempts += 1
        if self._sandbox_recovery_attempts > _MAX_SANDBOX_RECOVERY_ATTEMPTS:
            raise RecoveryExhausted(f"sandbox unreachable after {_MAX_SANDBOX_RECOVERY_ATTEMPTS} recovery attempts")

        await self._events.publish(
            self.session_id,
            {"type": "status", "text": "sandbox was lost -- provisioning a new one and resuming..."},
        )

        # Best-effort: the sandbox being abandoned here may genuinely be
        # gone (the real crash case), or -- confirmed happening in
        # practice, not just theoretical -- it may actually still be
        # alive and just slow (claude/long-running-task-reliability-plan.md
        # §B's timeout misclassification). Either way, drop it cleanly
        # instead of leaking a live, billed sandbox nothing will ever
        # reference again once `self._sandbox` below is reassigned.
        # `kill_sandbox()` already swallows failures internally.
        old_sandbox_id = self._sandbox.sandbox_id
        await self._sandbox.kill_sandbox()

        self._sandbox = await E2BSandbox.create(self._e2b_template, self._e2b_api_key)
        self._code_index.rebind_sandbox(self._sandbox)
        self._tool_context = self._build_tool_context()

        # Persist the replacement -- previously nothing did, meaning the
        # DB only ever knew about the *original* sandbox from session
        # start (backend/app/services/sandbox_orchestrator.py), and every
        # recovery cycle's replacement existed only in this worker's own
        # memory: untracked by the sweep, and lost entirely (with no
        # in-DB record to even know it existed) if this session's own
        # teardown was ever skipped.
        async with db_session_scope(self._session_factory) as db:
            repo = SandboxRepository(db)
            await repo.mark_terminated_by_e2b_id(old_sandbox_id, terminated_at=datetime.now(timezone.utc))
            await repo.create(
                session_id=self.session_id,
                e2b_sandbox_id=self._sandbox.sandbox_id,
                expires_at=datetime.now(timezone.utc) + _ORPHAN_SAFETY_NET_WINDOW,
            )

        fresh_token = await self._github_app.mint_installation_token(
            self._repo_context.installation_id, repository_ids=[self._repo_context.repo_github_id]
        )
        await self._connect_and_clone(fresh_token)
        await self._checkout_existing_branch()
        # Covers a case new to this recovery path since pause/resume was
        # added: if `_resume_sandbox()` (called from `_block_until_reply`)
        # raised and fell through to here, status is still "blocked" in
        # the DB -- `_block_until_reply`'s own `_update_status("running")`
        # never ran. Setting it here too means the DB never lags reality
        # regardless of which path led into this recovery.
        await self._update_status("running")
        await self._events.publish(self.session_id, {"type": "status", "text": "sandbox restarted, resuming"})

    # ------------------------------------------------------------------
    # Live workspace view (claude/live-workspace-view-plan.md) -- called
    # by routers/internal.py's file-browsing/diff endpoints, never by the
    # tool-calling loop itself. Pull-only, on demand: nothing here is
    # pushed proactively over SSE (§2/§3 of that plan).
    # ------------------------------------------------------------------

    async def list_repo_files(self) -> list[str]:
        """Tracked + untracked-but-not-ignored paths -- respects the
        repo's own .gitignore for free, so build output/node_modules/etc
        never show up without hand-maintaining a separate exclude list."""
        result = await self._sandbox.run_command(
            "git ls-files --cached --others --exclude-standard", cwd=_REPO_DIR
        )
        return [line for line in result.stdout.splitlines() if line]

    async def read_repo_file(self, path: str) -> str:
        """Real current working-tree content, including uncommitted
        edits -- may raise `FileNotFoundException`, left to the caller
        (routers/internal.py) to turn into a 404."""
        resolved = path if path.startswith("/") else f"{_REPO_DIR}/{path}"
        return await self._sandbox.read_file(resolved)

    async def file_content_at_ref(self, path: str, ref: str = "HEAD") -> str:
        """The file's content as of `ref` (defaults to HEAD, the last
        commit) -- the "before" half of a real Monaco `DiffEditor`
        comparison (claude/live-workspace-v2.md §4.1), which diffs two
        full text blobs itself rather than consuming a unified patch
        string the way `file_diff`/`DiffLines` did. Empty string for a
        path that doesn't exist at that ref (a file created since the
        last commit) -- correct for diffing purposes: Monaco then shows
        the whole file as newly added, which is exactly what it is."""
        result = await self._sandbox.run_command(f"git show {shlex.quote(ref)}:{shlex.quote(path)}", cwd=_REPO_DIR)
        return result.stdout if result.exit_code == 0 else ""

    async def file_diff(self, path: str) -> str:
        """Changes to one file since its last commit. Recomputed fresh on
        every call rather than cached, since it's only ever pulled for
        whichever single file the user currently has open."""
        result = await self._sandbox.run_command(f"git diff -- {shlex.quote(path)}", cwd=_REPO_DIR)
        return result.stdout

    async def cumulative_diff(self) -> str:
        """Everything changed this session vs. the default branch -- what
        the eventual PR diff will actually look like. Pulled once by the
        frontend whenever the session goes `blocked`, for the
        confirm-before-PR moment (plan §4)."""
        result = await self._sandbox.run_command(
            f"git diff {shlex.quote(self._repo_context.default_branch)}...HEAD", cwd=_REPO_DIR
        )
        return result.stdout

    async def teardown_sandbox(self) -> None:
        """Called exactly once, from `run_owned_session`'s `finally`
        (loop/ownership.py) -- the single choke point that runs no
        matter how `run()` exits. Closes a real gap (plan §5): nothing
        in this codebase called `kill_sandbox()` before this, so a
        session that went idle or failed just left its sandbox running,
        billed, until the untouched 4-hour hard cap. Safe to call
        against an already-gone sandbox -- `kill_sandbox()`'s own
        `except SandboxException: pass` treats that as a no-op."""
        await self._sandbox.kill_sandbox()
        async with db_session_scope(self._session_factory) as db:
            await SandboxRepository(db).mark_terminated_by_e2b_id(
                self._sandbox.sandbox_id, terminated_at=datetime.now(timezone.utc)
            )

    # ------------------------------------------------------------------
    # Plan mode (claude/plan-mode-plan.md)
    # ------------------------------------------------------------------

    async def _load_base_commit(self) -> str | None:
        """The commit this session branched from -- the baseline anchor for
        verification (claude/verification-baseline-plan.md).

        Read from Postgres rather than held in memory because it is written
        once, by `_create_working_branch`, which may well have run in a
        different worker incarnation entirely (any resumed session). Same
        reasoning as `_is_first_run`, which reads the same column.
        """
        async with db_session_scope(self._session_factory) as db:
            return await db.scalar(
                text("SELECT base_commit FROM sessions WHERE id = :session_id"),
                {"session_id": self.session_id},
            )

    async def _resolve_plan_phase(self) -> None:
        """Load the persisted plan state and settle what phase we're in.

        Called once per claim, after history is loaded. Three outcomes:
        plan mode is off (nothing to do); the plan is already approved
        (full tools); or a plan is awaiting approval, in which case the
        newest user message decides whether this claim is the approval.
        """
        async with db_session_scope(self._session_factory) as db:
            self._plan_mode, self._plan_phase, self._plans = await SessionRepository(db).get_plan_state(
                self.session_id
            )
        if not self._plan_mode:
            return

        # The prompt is built in __init__, before this state is known --
        # rebuild it now that it is. Phrased to stay accurate in both
        # phases, so an approval mid-session doesn't need a second variant.
        self._system_prompt = build_system_prompt(
            repo_full_name=self._repo_context.repo_full_name,
            default_branch=self._repo_context.default_branch,
            repo_dir=_REPO_DIR,
            plan_mode=True,
        )

        current = self._current_plan()
        if current:
            self._last_plan_steps = current.get("steps")

        if self._plan_phase == "proposed":
            if self._latest_user_text_has_approval():
                await self._approve_current_plan()
            else:
                # The user replied to the proposal with something other
                # than an approval -- a question, or a change request.
                # Stay gated (never grant edit rights on an ambiguous
                # reply) and tell the model what its options are, so it
                # revises and re-proposes rather than silently trying to
                # edit and hitting refusals.
                self._history.append({"role": "user", "content": [{"type": "text", "text": _PLAN_GATE_NOTICE}]})

        logger.info("session %s: plan phase %s", self.session_id, self._plan_phase)

    def _latest_user_text_has_approval(self) -> bool:
        for message in reversed(self._history):
            if message.get("role") != "user":
                continue
            for block in message.get("content", []):
                if isinstance(block, dict) and block.get("type") == "text":
                    return PLAN_APPROVAL_MARKER in str(block.get("text", ""))
            # A user turn that carries only tool_results isn't a real reply
            # from the human -- keep looking further back.
            continue
        return False

    def _current_plan(self) -> dict | None:
        return self._plans[-1] if self._plans else None

    @property
    def _plan_gate_active(self) -> bool:
        """True while the agent must not be able to change anything."""
        return self._plan_mode and self._plan_phase != "approved"

    def _visible_schemas(self) -> list[dict]:
        """What the model is actually offered this turn.

        Withholding the schema is the enforcement, not a hint: a tool the
        model cannot see is one it cannot call. `_dispatch` re-checks
        anyway, because a model can hallucinate a tool name it was never
        shown and the gate must hold in that case too.
        """
        schemas = self._tools.schemas()
        if not self._plan_gate_active:
            return schemas
        return [schema for schema in schemas if schema["name"] in _PLANNING_TOOL_NAMES]

    async def _approve_current_plan(self) -> None:
        self._plan_phase = "approved"
        current = self._current_plan()
        if current is not None:
            current["approved"] = True
        await self._save_plan_state()
        await self._events.publish(
            self.session_id,
            {"type": "plan_update", "steps": (current or {}).get("steps", []), "phase": "approved"},
        )

    async def _save_plan_state(self) -> None:
        async with db_session_scope(self._session_factory) as db:
            await SessionRepository(db).save_plan_state(
                self.session_id, phase=self._plan_phase, plans=self._plans
            )

    async def _record_proposed_plan(self, steps: list[dict], summary: str) -> None:
        """A proposal either starts a new plan or revises the pending one.

        Revising in place rather than appending matters for the lifecycle:
        `plans` is one entry per *task*, not one per call, so several
        rounds of "propose -> user asks for changes -> propose again"
        before approval must collapse into the single plan that task
        eventually runs under.
        """
        current = self._current_plan()
        entry = {
            "steps": steps,
            "summary": summary,
            "approved": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        if current is not None and not current.get("approved"):
            self._plans[-1] = entry
        else:
            self._plans.append(entry)
        self._plan_phase = "proposed"
        self._last_plan_steps = steps
        await self._save_plan_state()

    async def _record_plan_progress(self, steps: list[dict]) -> None:
        current = self._current_plan()
        if current is None:
            # update_plan without a prior proposal -- legitimate when plan
            # mode is off, since then it is the only plan tool that matters.
            self._plans.append({"steps": steps, "summary": "", "approved": not self._plan_mode})
        else:
            current["steps"] = steps
        self._last_plan_steps = steps
        await self._save_plan_state()

    def _maybe_nudge_plan_drift(self) -> None:
        """Soft nudge, same shape as `_maybe_nudge_commit`: the model has
        done a lot of work without touching its plan, so the panel the
        user is watching has gone stale. Injects a reminder rather than
        forcing anything -- the model is still the one that decides what
        the plan should now say."""
        if not self._plan_mode or self._plan_gate_active or self._plan_drift_nudge_sent:
            return
        if self._tool_calls_since_plan_update < _PLAN_DRIFT_THRESHOLD:
            return
        self._plan_drift_nudge_sent = True
        self._history.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"[automatic reminder] You've made {self._tool_calls_since_plan_update} tool calls "
                            "without updating your plan, so what the user is watching no longer reflects what "
                            "you're doing. Call update_plan with the current state -- mark finished steps done, "
                            "mark what you're on now in_progress, and revise the steps if what you've learned "
                            "has changed them."
                        ),
                    }
                ],
            }
        )

    def _start_code_index(self) -> None:
        """Kick off the code-graph build concurrently with the first LLM
        turn (claude/code-graph-plan.md: "at clone, in the background").

        Deliberately not awaited. Session start is the latency-sensitive
        part of the product, and blocking every session on an index build
        would be paid even by sessions that never ask a structural
        question. Graph tools await readiness themselves with their own
        bounded timeout, so a very early graph call still gets a correct
        answer rather than an empty one.
        """
        if self._code_index_task is not None:
            return
        self._code_index_task = asyncio.create_task(self._code_index.build())

    async def _refresh_code_index_from_status(self, changed: list[str]) -> None:
        """Shell-driven edits (sed, codegen, a build step) never touch the
        editor tools, so `_dispatch`'s per-write refresh can't see them.
        The git-status sync already exists to catch exactly that class of
        change for the file tree; the graph rides the same signal."""
        if changed:
            await self._code_index.refresh_paths(changed)

    def _build_tool_context(self) -> ToolContext:
        return ToolContext(
            session_id=self.session_id,
            sandbox=self._sandbox,
            events=self._events,
            repo_id=self._repo_context.repo_id,
            repo_full_name=self._repo_context.repo_full_name,
            repo_dir=_REPO_DIR,
            default_branch=self._repo_context.default_branch,
            base_branch=self._repo_context.base_branch,
            secrets=_ScopedSecrets(self._session_factory),
            github=self._github_client,
            record_pr_opened=self._record_pr_opened,
            code_index=self._code_index,
        )

    # ------------------------------------------------------------------
    # Persistence helpers -- each opens its own short-lived DB session
    # (see the module docstring for why that's required here)
    # ------------------------------------------------------------------

    async def _append_event(
        self,
        *,
        type: str,
        payload: list[dict],
        tool_name: str | None = None,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        full_output: str | None = None,
    ) -> int:
        """Append one durable event and publish it with the `seq` it was
        assigned.

        The `seq` matters on the wire, not just in the table: it is the SSE
        event id a reconnecting browser sends back as `Last-Event-ID`, and it
        is what lets the live tail be de-duplicated against a backfill that may
        overlap it.

        Raises `SessionFenced` if we no longer own this session -- which the
        caller must not retry. See `exceptions.SessionFenced`.
        """
        async with db_session_scope(self._session_factory) as db:
            events = EventRepository(db)
            seq = await events.append(
                session_id=self.session_id,
                worker_id=self._worker_id,
                epoch=self._epoch,
                type=type,
                payload=payload,
                tool_name=tool_name,
                started_at=started_at,
                finished_at=finished_at,
            )
            if full_output is not None:
                # Untruncated output goes beside the log, never inside it --
                # `events` is on the SSE backfill read path now, and a
                # megabyte build log stored inline would be dragged through
                # every reconnect (§9, "the payload size problem").
                await events.save_tool_output(session_id=self.session_id, seq=seq, content=full_output)
        await self._events.publish(self.session_id, {"type": type, "payload": payload, "seq": seq})
        return seq

    async def _append_message(self, *, role: str, content: list[dict]) -> int:
        return await self._append_event(type=_EVENT_TYPE_FOR_ROLE[role], payload=content)

    async def _load_history(self) -> list[dict]:
        async with db_session_scope(self._session_factory) as db:
            return await EventRepository(db).load_history(self.session_id)

    async def _update_status(self, status: str) -> None:
        """Publish-only now. The `sessions.status` column is written by the
        coordination path -- `claim()` sets `running`, `release()` sets the
        resting state -- and both are fenced. An unfenced write from here could
        stomp a status set by whichever worker legitimately owns the session,
        which is exactly the class of bug the fencing check exists to stop."""
        # Previously DB-only -- the frontend's `sessions` list (sidebar
        # status dots, the composer's canReply gate) had no real-time
        # signal for this at all, only a poll that doesn't even start if
        # the only known session was already idle (exactly the case a
        # freshly-resumed session is in). The free-text `status` events
        # published elsewhere in this file are a different thing (a
        # human-readable progress banner, e.g. "cloning repository...")
        # and were never meant to carry the actual status enum.
        await self._events.publish(self.session_id, {"type": "session_status", "status": status})

    async def _record_pr_opened(self, branch_name: str, pr_number: int, pr_url: str) -> None:
        async with db_session_scope(self._session_factory) as db:
            await SessionRepository(db).update_pr_info(
                self.session_id, status="running", branch_name=branch_name, pr_number=pr_number, pr_url=pr_url
            )


def _baseline_note(result) -> str:
    """One line in the PR body about what the verification actually proved.

    A gate that passed on "no *new* failures" is a materially weaker
    guarantee than one that passed on "everything is green", and a reviewer
    who is not told the difference will assume the stronger one. Saying so
    costs a line.
    """
    if result.baseline_checked and result.baseline_was_red:
        return (
            "- Note: some tests were already failing before this change (they need services "
            "unavailable in the sandbox). The verifier compared against that baseline and confirmed "
            "no *new* failures -- it did not confirm a fully green suite.\n"
        )
    if not result.baseline_checked:
        return ""
    return "- Verified against a clean baseline at the commit this session started from.\n"


def _summarize(input: dict) -> str:
    text = str(input)
    return text if len(text) <= 200 else text[:197] + "..."


def _first_user_text(history: list[dict]) -> str | None:
    """The session's original instruction -- what the verifier is given
    as "the issue" to check the fix against (see
    _run_verification_gate). `history[0]` is this on every fresh session
    (see `run()`); walking the list rather than trusting index 0 also
    makes this correct after a crash-recovery rehydrate, where the loaded
    history's exact shape isn't something this method should assume."""
    for message in history:
        if message.get("role") != "user":
            continue
        for block in message.get("content", []):
            if block.get("type") == "text":
                return block["text"]
    return None


def _estimate_tokens(history: list[dict]) -> int:
    """Rough `chars/4` approximation over every content block's text --
    see `_COMPACTION_TOKEN_THRESHOLD`'s comment for why an exact tokenizer
    isn't needed here."""
    total_chars = 0
    for message in history:
        for block in message["content"]:
            if block["type"] == "text":
                total_chars += len(block["text"])
            elif block["type"] == "tool_use":
                total_chars += len(block["name"]) + len(str(block["input"]))
            elif block["type"] == "tool_result":
                total_chars += len(str(block["content"]))
    return total_chars // _CHARS_PER_TOKEN_ESTIMATE
