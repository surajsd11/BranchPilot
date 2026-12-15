"""
Agent-loop-specific exceptions. Mirrors backend/app/exceptions.py's
pattern: typed exceptions raised by services/tools, translated to a
concrete response in exactly one place (routers/internal.py's exception
handlers, or SessionWorker's own catch sites for ones that never reach
the HTTP layer at all).
"""


class SandboxUnreachableError(Exception):
    """Raised by SandboxPort implementations when the sandbox itself is
    gone or unreachable -- a connection/infra failure, not a command
    that simply exited non-zero. SessionWorker treats this completely
    differently from an ordinary tool_result (plan §5.5): the model
    can't fix it by trying a different command, it needs sandbox-crash
    recovery."""


class RecoveryExhausted(Exception):
    """Raised when sandbox-crash recovery (plan §5.5) has already
    retried the bounded number of times and the sandbox is still
    unreachable -- the session gets marked `failed` rather than retrying
    forever against a genuine E2B outage."""


class SessionAlreadyOwned(Exception):
    """Raised when `/internal/sessions/{id}/start` is asked to claim a
    session that's already owned by a live instance (Redis `SET ... NX`
    failed) -- a duplicate/retried start call, not a normal first claim."""


class SessionFenced(Exception):
    """Raised when a write is rejected because this worker no longer owns the
    session at the epoch it claimed at (claude/NewArchitecture.md §5.4).

    This is *not* a retryable error. It means another worker legitimately took
    the session over -- typically because this process paused long enough
    (GC, a slow query, a network partition) for its lease to expire. The
    correct response is to stop the turn, discard buffered work, tear down the
    sandbox and let go: retrying would recreate exactly the duplicate-loop
    failure the fencing check exists to prevent.
    """


class TurnBlocked(Exception):
    """Raised to unwind the loop when a turn ends waiting on a human --
    `message_user(BLOCK)`, the circuit breaker, or a turn that produced plain
    text with no tool call (claude/NewArchitecture.md §5.5).

    Under the old design the worker simply *waited* on an in-memory queue for
    the user's reply, holding a worker slot and a live sandbox for however long
    the human took. Now it releases the session instead: the reply is appended
    to the log by backend, which flips the session back to `runnable`, and
    whichever worker claims it next resumes from the log. Nothing has to find
    the original process, because there no longer is one.
    """
