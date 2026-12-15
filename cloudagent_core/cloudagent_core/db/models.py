"""
SQLAlchemy ORM models -- the single source of truth for the database
schema. Alembic (see cloudagent_core/alembic/) reads `Base.metadata` from
this file to autogenerate migrations, so this file and the actual
database schema should never be able to drift apart for long.

Both `backend` and (later) `agent_loop` import these same classes, so a
`Session` row means exactly the same thing in both services -- there's no
translation layer or duplicated schema to keep in sync by hand.

--- A short SQLAlchemy 2.0 primer, for anyone new to it ---

- `Mapped[X]` is a type hint that also tells SQLAlchemy "this Python
  attribute maps to a database column, and its type is derived from X".
  `Mapped[str | None]` means a nullable text column, for example.
- `mapped_column(...)` is where you configure the actual column further:
  type overrides, defaults, foreign keys, uniqueness, indexing.
- `relationship(...)` is *not* a column. It's a Python-side convenience
  for navigating between related objects (e.g. `session.user` instead of
  a manual join/query) -- SQLAlchemy resolves it lazily via a separate
  query unless you explicitly ask it to eager-load.
- Every table below uses a random UUID primary key rather than an
  auto-incrementing integer, via the `_uuid_pk()` helper. Two reasons:
  it doesn't leak "how many rows exist" the way a sequential ID does, and
  it can be generated client-side (e.g. by agent_loop before a DB round
  trip) if that's ever useful, which a DB-assigned integer can't be.
"""

import uuid
from datetime import datetime

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, Index, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql import func


class Base(DeclarativeBase):
    """Every mapped model below inherits from this. SQLAlchemy uses
    `Base.metadata` (which collects every subclass's table definition) as
    the thing Alembic compares the live database against when
    autogenerating a migration.

    `type_annotation_map` overrides what a bare `Mapped[datetime]`
    compiles to, project-wide: `DateTime(timezone=True)` instead of
    SQLAlchemy's plain (timezone-naive) default. This exists because of a
    real bug, not preemptively -- `SandboxOrchestrator.provision()`
    assigns `datetime.now(timezone.utc)` (timezone-*aware*) to
    `Sandbox.expires_at`, and without this override that column would be
    a naive `TIMESTAMP`, which asyncpg flatly refuses to accept an aware
    datetime for. Every `*_at` column in this file follows the same
    convention (assigned via `datetime.now(timezone.utc)` wherever the
    app sets one at all), so fixing it once here, for every column,
    beats patching individual columns as each one happens to get
    exercised for the first time.
    """

    type_annotation_map = {datetime: DateTime(timezone=True)}


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = _uuid_pk()
    # GitHub's own numeric user ID -- stable even if the user renames
    # their GitHub account, which `github_login` is not.
    github_user_id: Mapped[int] = mapped_column(unique=True, index=True)
    github_login: Mapped[str]
    email: Mapped[str | None]
    avatar_url: Mapped[str | None]
    # Beta access gate: False until the admin (Settings.admin_github_login,
    # backend-only) clicks the one-click approve link emailed to them at
    # signup -- see AuthService.handle_oauth_callback and
    # routers/auth.py's /approve. The admin's own row is force-set True on
    # every login (UserRepository.upsert), so this never blocks them.
    # `get_approved_user` (dependencies.py) is what actually enforces this
    # on every route that isn't just "check who I am" (/me) or /logout.
    approved: Mapped[bool] = mapped_column(default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    installations: Mapped[list["GithubInstallation"]] = relationship(back_populates="user")
    sessions: Mapped[list["Session"]] = relationship(back_populates="user")


class GithubInstallation(Base):
    """One row per GitHub App installation -- roughly, one row per GitHub
    org/user account that has installed the App and granted it access to
    some repos."""

    __tablename__ = "github_installations"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    installation_id: Mapped[int] = mapped_column(unique=True, index=True)  # GitHub's own ID for this installation
    account_login: Mapped[str]
    account_type: Mapped[str]  # "User" or "Organization", verbatim from GitHub's API
    suspended_at: Mapped[datetime | None]
    # When we last re-fetched this installation's repo list from GitHub.
    # NULL until the first sync ever runs. GithubService checks this
    # against a staleness threshold before deciding whether a repo-list
    # read needs to trigger a fresh GitHub call -- see
    # GithubService.list_repos_for_user(). Timezone-aware via
    # `Base.type_annotation_map` (see the comment on `Base` above).
    last_synced_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    user: Mapped["User"] = relationship(back_populates="installations")
    repos: Mapped[list["Repo"]] = relationship(back_populates="installation")


class Repo(Base):
    __tablename__ = "repos"

    id: Mapped[uuid.UUID] = _uuid_pk()
    installation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("github_installations.id"), index=True)
    github_repo_id: Mapped[int] = mapped_column(unique=True, index=True)
    owner: Mapped[str]
    name: Mapped[str]
    default_branch: Mapped[str]
    private: Mapped[bool]
    last_synced_at: Mapped[datetime] = mapped_column(server_default=func.now())

    installation: Mapped["GithubInstallation"] = relationship(back_populates="repos")
    sessions: Mapped[list["Session"]] = relationship(back_populates="repo")


class Session(Base):
    """One chat session against one repo.

    Naming note: this clashes in spirit with SQLAlchemy's own `Session`
    class (the DB connection / unit-of-work object used throughout this
    codebase as `AsyncSession`). The two are never imported unqualified
    into the same file, so it hasn't caused an actual bug, but it's worth
    knowing about the moment you see the word "Session" and pausing on
    which one is meant.
    """

    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), index=True)
    repo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repos.id"), index=True)
    # One of: starting | runnable | running | blocked | idle | done | failed.
    # `runnable` (queued for any worker to claim) and `done` (the agent
    # called message_user(DONE)) both arrived with the Postgres-coordination
    # rework (claude/NewArchitecture.md) and were missing from this list --
    # which is how `done` ended up un-resumable: the places that enumerate
    # "statuses that accept a message" were written against this comment.
    # Deliberately a plain string column for now rather than a DB enum --
    # easy to widen the state machine later without a migration that
    # touches the column type. See .Arch/backend-lld-plan.md §3 (State
    # pattern) for where this might graduate to a real class.
    status: Mapped[str] = mapped_column(default="starting")
    # --- Coordination columns (claude/NewArchitecture.md §4.2) ---------------
    # Ownership, liveness and fencing all live here rather than in Redis TTL
    # keys. `owner_id`/`owner_epoch` identify *which incarnation of which
    # worker* holds this session; every event append is conditional on them
    # still matching (§5.4), which is what makes a paused-then-resumed worker
    # unable to keep writing after its lease was reassigned. `lease_until` is
    # never "expired" by anything -- it is simply a timestamp that `now()`
    # eventually moves past, at which point the claim query (§5.2) sees the
    # row as available. Nothing polls for the expiry.
    owner_id: Mapped[str | None]
    owner_epoch: Mapped[int | None] = mapped_column(BigInteger)
    lease_until: Mapped[datetime | None]
    # Monotonic per-session event counter -- the allocator for `events.seq`.
    # Bumped in the same statement that appends the event so the two can never
    # disagree (see EventRepository.append).
    seq: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    # Git checkpoint span for the crash-recovery rebuild path (§7.2).
    base_commit: Mapped[str | None]
    head_commit: Mapped[str | None]
    # Incremented on every takeover of a crashed owner -- the poison-detection
    # signal from §7.4 (a command that kills its sandbox on every rebuild).
    crash_count: Mapped[int] = mapped_column(default=0, server_default="0")
    title: Mapped[str | None]
    branch_name: Mapped[str | None]
    # The branch `branch_name` was created from -- set at session creation
    # alongside `branch_name` now (claude/session-resume-plan.md), not
    # just derivable from the repo's overall default: a session can be
    # based on any existing branch, not only the default one. Needed by
    # git_create_pr to open the PR against the right base.
    base_branch: Mapped[str | None]
    pr_number: Mapped[int | None]
    pr_url: Mapped[str | None]
    # --- Plan mode (claude/plan-mode-plan.md) --------------------------------
    # Whether this session requires the agent to propose a plan and get the
    # user's approval before it is allowed to edit anything. Per-session so a
    # user can opt out for a trivial task without a global switch.
    plan_mode: Mapped[bool] = mapped_column(default=True, server_default="true")
    # researching -> proposed -> approved. Plain string for the same reason
    # `status` is (see its comment): widening the machine later shouldn't need
    # a column-type migration.
    #
    # This MUST be persisted rather than held in memory like
    # `_verification_attempts`. Under the current architecture a worker
    # *exits* while waiting for a human (`_block_until_reply` raises
    # TurnBlocked and the session is released), so the proposal and the
    # approval are handled by two different worker incarnations. A worker
    # that rehydrated into the wrong phase would either hand an unapproved
    # agent the editor tools or deadlock an approved one behind a gate it
    # had already cleared.
    plan_phase: Mapped[str] = mapped_column(default="researching", server_default="researching")
    # An *ordered list* of plans, one per task, not a single plan: a session
    # that opens a PR, ends, and is later resumed with a new instruction gets
    # a new plan cycle rather than accumulating steps forever (see the plan
    # doc's "Plan lifecycle across tasks in one session"). Each entry is
    # {"steps": [{"id", "text", "status"}], "approved": bool}.
    plans: Mapped[list] = mapped_column(JSONB, default=list, server_default="[]")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())
    last_active_at: Mapped[datetime] = mapped_column(server_default=func.now())

    user: Mapped["User"] = relationship(back_populates="sessions")
    repo: Mapped["Repo"] = relationship(back_populates="sessions")
    sandboxes: Mapped[list["Sandbox"]] = relationship(back_populates="session")
    messages: Mapped[list["Message"]] = relationship(back_populates="session")


class Sandbox(Base):
    """Many-to-one against Session, on purpose: resuming a session after
    its sandbox was torn down spins up a *new* sandbox row rather than
    reusing the old one, so a session's full sandbox history stays
    visible instead of being overwritten."""

    __tablename__ = "sandboxes"

    id: Mapped[uuid.UUID] = _uuid_pk()
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sessions.id"), index=True)
    e2b_sandbox_id: Mapped[str]
    status: Mapped[str] = mapped_column(default="creating")  # creating | running | paused | terminated
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    expires_at: Mapped[datetime | None]
    token_expires_at: Mapped[datetime | None]
    terminated_at: Mapped[datetime | None]

    session: Mapped["Session"] = relationship(back_populates="sandboxes")


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("session_id", "sequence_no"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sessions.id"), index=True)
    role: Mapped[str]  # "user" | "assistant" | "tool"
    # A list of provider-neutral content blocks -- NOT any single vendor's
    # raw wire format. Each element is one of:
    #   {"type": "text", "text": "..."}
    #   {"type": "tool_use", "id": "...", "name": "...", "input": {...}}
    #   {"type": "tool_result", "tool_use_id": "...", "content": "...", "is_error": bool}
    # Both agent_loop/app/llm/anthropic_client.py and llama_client.py
    # translate *to* this shape when persisting and *from* it when
    # reconstructing history for the next LLM call -- see
    # claude/agent-loop-plan.md §4.3 for why this exists: storing a
    # single provider's native format would permanently couple this
    # column to whichever LLM was chosen first, which stopped being an
    # acceptable trade the moment supporting more than one provider
    # became a real goal instead of a hypothetical.
    content: Mapped[dict] = mapped_column(JSON)
    sequence_no: Mapped[int]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    session: Mapped["Session"] = relationship(back_populates="messages")
    tool_calls: Mapped[list["ToolCall"]] = relationship(back_populates="message")


class ToolCall(Base):
    __tablename__ = "tool_calls"

    id: Mapped[uuid.UUID] = _uuid_pk()
    message_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("messages.id"), index=True)
    tool_name: Mapped[str]
    tool_use_id: Mapped[str]  # Anthropic's own id for this specific tool_use content block
    input: Mapped[dict] = mapped_column(JSON)
    output: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(default="pending")  # pending | success | error
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]

    message: Mapped["Message"] = relationship(back_populates="tool_calls")


class Worker(Base):
    """One row per agent_loop *process incarnation*
    (claude/NewArchitecture.md §4.1, §5.3).

    `id` is deliberately not a UUID: it is the platform's own stable machine
    identity (`FLY_MACHINE_ID`), so a crashed-and-restarted worker comes back
    with the *same id as its own zombie*. `epoch` is what distinguishes the
    incarnations -- bumped on every startup, so the previous incarnation's
    heartbeat (`WHERE id = :id AND epoch = :epoch`) matches zero rows and it
    learns it is stale from a statement it was running anyway.

    Heartbeat is per-worker, not per-session: two statements every 10s
    regardless of how many sessions this process holds. That is what makes the
    scheme O(workers) rather than O(sessions).
    """

    __tablename__ = "workers"

    id: Mapped[str] = mapped_column(primary_key=True)
    epoch: Mapped[int] = mapped_column(BigInteger)
    last_heartbeat: Mapped[datetime] = mapped_column(server_default=func.now())
    # The one thing in this architecture that is still *addressed*, and only
    # for the pull-only live-workspace proxies (file tree, file content,
    # diffs): those need the process that actually holds the sandbox handle.
    # Nothing on the session's critical path uses it -- messages, events and
    # claims never address anybody -- so a stale or missing url degrades the
    # workspace view alone.
    url: Mapped[str | None]


class Event(Base):
    """The durable, append-only conversation log
    (claude/NewArchitecture.md §4.1).

    Supersedes `messages` + `tool_calls`. `seq` is monotonic per session and
    does three jobs at once: the SSE event id (`Last-Event-ID`), the ordering
    guarantee, and the cursor a reconnecting browser backfills from.

    Granularity is deliberately *coarse* -- one row per LLM response, with
    `payload` holding that response's whole content-block list (text and
    `tool_use` together), exactly mirroring what `SessionWorker._history`
    already builds. Splitting blocks into separate rows would force rehydrate
    to reconstruct the tool_use/tool_result pairing, which is precisely the
    fragile step `MessageRepository.load_history` documents today.

    There is deliberately no `tool_call` event type: `tool_use` blocks already
    live inside the preceding `assistant_msg` payload (where the LLM needs
    them), and "still running" is derivable as `tool_use` with no matching
    `tool_result` yet. Storing it again would be duplication.

    `payload` is the content-block list verbatim, so rehydrate is
    `{"role": role_for(type), "content": payload}` with no transformation.
    Structured metadata that we want to *query* (NFR-15's tool name and
    timing) lives in real columns instead of being buried in the JSON.
    """

    __tablename__ = "events"
    # Hash, not range-on-time: every read here is `WHERE session_id = ...` with
    # no time predicate, so time partitioning would prune nothing -- and it
    # would force `created_at` into the primary key, which would stop the
    # database enforcing that `seq` is unique per session. That uniqueness is
    # what makes `seq` usable as the SSE event id. See migration 54379e39ded1.
    __table_args__ = (
        # Supports the retention sweep's "everything for these finished
        # sessions" delete without making it scan a partition.
        Index("ix_events_session_created", "session_id", "created_at"),
        {"postgresql_partition_by": "HASH (session_id)"},
    )

    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sessions.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # user_msg | assistant_msg | tool_result
    type: Mapped[str]
    payload: Mapped[list] = mapped_column(JSONB)
    # NFR-15 ("every tool call ... tool name, input, output, status, timing").
    # Only populated on `tool_result` rows; the tool's *input* lives in the
    # `tool_use` block of the preceding assistant_msg.
    tool_name: Mapped[str | None]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ToolOutput(Base):
    """Untruncated tool output, split out of the hot path
    (claude/NewArchitecture.md §9, "the payload size problem").

    `tools/base.py` deliberately keeps two versions of every tool result: a
    head+tail-truncated one for the LLM's context, and the full one for the
    live workspace view. `events.payload` carries the truncated version --
    because `events` is on the *read* path now (every SSE reconnect backfills
    from it), and dragging megabyte build logs through that path would be the
    difference between a ~2KB row and an unbounded one.

    The full output lands here instead, keyed by the same (session_id, seq),
    and is read only when a user actually expands a tool card.
    """

    __tablename__ = "tool_outputs"
    # Partitioned the same way as `events`, for the same reasons: identical PK
    # shape and identical access pattern (always by session, usually by
    # (session, seq)).
    __table_args__ = {"postgresql_partition_by": "HASH (session_id)"}

    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("sessions.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    content: Mapped[str] = mapped_column(Text)


# The claim query (§5.2) only ever scans runnable sessions, never the whole
# table -- this partial index is what keeps that true as `sessions` grows.
Index(
    "ix_sessions_runnable",
    Session.status,
    Session.updated_at,
    postgresql_where=(Session.status == "runnable"),
)

# ...and this one keeps it true for the claim query's *other* branch,
# `status = 'running' AND lease_until < now()`. With only the index above the
# OR could not be answered from indexes at all, so the hottest query in the
# system seq-scanned every session ever created, ~20x/s per busy worker
# (claude/Bugs/DB_bugs.md #4). With both, it is a BitmapOr over two tiny
# partial indexes. `now()` cannot appear in an index predicate (not
# immutable), hence `lease_until` as the key and the status as the predicate.
Index(
    "ix_sessions_running_lease",
    Session.lease_until,
    postgresql_where=(Session.status == "running"),
)

# The sandbox sweep's "expired and still live" query (DB_bugs.md #8). The
# predicate keeps the index sized to live sandboxes: terminating one removes
# its entry, so it never grows with every sandbox that has ever existed.
Index(
    "ix_sandboxes_expiring",
    Sandbox.expires_at,
    postgresql_where=Sandbox.terminated_at.is_(None),
)


class Secret(Base):
    """A repo-scoped secret (e.g. an API key a session's sandbox needs).

    Only `name` is ever exposed to the LLM/tool layer (the `list_secrets`
    tool, per .Arch/architecture-plan.md §4) -- `value` goes straight from
    this table into the sandbox's environment variables at creation time,
    bypassing LLM context entirely. See Requirements/requirements.md NFR-1.

    **`value` is NOT encrypted.** Nothing writes this table yet. The column
    was called `encrypted_value` with no key, cipher or KMS behind it, which
    invites whoever builds the creation flow to store plaintext under a name
    promising otherwise (claude/Bugs/DB_bugs.md #11). Encrypt before the
    first write and rename it back when that is real.

    `(repo_id, name)` is unique because these become environment variables:
    two `OPENAI_API_KEY` rows would make the credential a session runs with
    depend on row order. It is also the creation flow's upsert target.
    """

    __tablename__ = "secrets"
    __table_args__ = (UniqueConstraint("repo_id", "name", name="uq_secrets_repo_id_name"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    repo_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("repos.id"), index=True)
    name: Mapped[str]
    value: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
