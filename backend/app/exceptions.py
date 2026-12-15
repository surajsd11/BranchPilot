"""
Business-level exceptions, raised by services and translated to HTTP
responses in exactly one place: the exception handlers registered in
main.py. This keeps routers free of `try/except` boilerplate -- a router
just calls a service method and trusts that any business-rule failure
will surface as the right status code automatically.
"""


class PermissionDenied(Exception):
    """Raised when a user asks for something that exists but isn't
    theirs -- e.g. a repo_id or session_id that belongs to someone else.
    Deliberately the same exception (and the same 403/404-shaped
    response) whether the row is missing entirely or just not owned by
    this user, so we never leak "that row exists, you just can't see it"
    to an attacker probing IDs."""


class NotFound(Exception):
    """Raised when a referenced row genuinely doesn't exist (as opposed
    to existing-but-not-yours, which is PermissionDenied)."""


class AgentLoopUnavailable(Exception):
    """Raised when an Agent Loop HTTP call fails. For a newly created
    session, SessionService tears down the billed sandbox before raising;
    for a follow-up message, it reports a retryable failure rather than
    risking a duplicate delivery by resuming after an ambiguous request.
    In both cases this replaces a raw, unhandled httpx exception with a
    typed 503 response -- see SessionService.create_session and
    SessionService.forward_message."""


class RepoNotAccessible(Exception):
    """Raised when a repo exists in our DB and belongs to the right user,
    but GitHub itself rejects a token-mint scoped to it -- meaning access
    was revoked on GitHub's side (repo removed from the installation,
    installation suspended, etc.) since we last synced. Distinct from
    PermissionDenied: this isn't about who's asking, it's about the
    repo genuinely no longer being usable right now."""


class SessionNotActive(Exception):
    """Raised by AgentLoopClient's live-workspace proxies when
    `sessions.owner_id`/`workers.url` names no live owner for this
    session -- it already finished, or it's genuinely orphaned pending
    Agent Loop's own crash-recovery sweep. Distinct from a network-level
    AgentLoopUnavailable: Agent Loop itself may be perfectly reachable,
    this specific session just isn't running anywhere right now."""


class SessionLimitReached(Exception):
    """Raised by SessionService.create_session once the requesting user
    has 3 sessions total, in any status -- a lifetime cap for this beta,
    not a concurrency limit (cost containment: every session, even one
    that's since gone idle or failed, already spent a real, billed E2B
    sandbox and LLM calls -- same concern as the approval gate in
    dependencies.py)."""


class SessionFilesGone(Exception):
    """An ended session's files can be served from neither its sandbox nor
    GitHub, because the branch no longer exists there.

    Its own type rather than a generic failure because it is the expected
    outcome for a large share of finished sessions, not a malfunction:
    GitHub's "automatically delete head branches" setting is on by default
    for many repositories, so a merged session's branch is usually gone.
    The user needs to be told that specifically -- "this branch was deleted
    after the PR merged" is a complete explanation; "files unavailable" is
    a mystery."""


class SessionPrAlreadyMerged(Exception):
    """Raised by SessionService._refuse_if_pr_merged when a resume is
    attempted on a session whose PR already merged -- GitHub has no
    "reopen and add commits" for a merged PR (unlike one that's simply
    closed), so this refuses outright rather than silently continuing on
    a branch whose work is already fully upstream. See
    claude/session-resume-plan.md."""


class FileNotFoundOnSandbox(Exception):
    """Raised by AgentLoopClient.read_file when the requested path
    doesn't exist in the sandbox's current working tree -- surfaced as a
    plain 404, not a 502/500: the request itself was fine, the path just
    isn't there right now (deleted, renamed, or never existed). See
    claude/live-workspace-view-plan.md §3."""


class GithubUnavailable(Exception):
    """Raised by AuthService.handle_oauth_callback when GitHub's own API
    fails mid-login (a transient 5xx, rate limiting, or a network-level
    failure) -- not a bug in our request, GitHub's side just wasn't able
    to answer right now. Distinct from every other exception in this file
    in one way: the route that raises it (auth.py's /callback) is a
    top-level browser navigation, not an XHR call from the SPA, so it's
    caught and turned into a redirect back to the frontend with an error
    indicator instead of a JSON body -- a raw JSON response would just
    render as plain text in the browser for a navigation like this one."""


class SessionNotAcceptingMessages(Exception):
    """Raised when a user sends a message to a session whose status does not
    accept one -- in practice `running` or `done`
    (claude/NewArchitecture.md §5.1).

    Deliberately a refusal rather than a queue. We do not support mid-turn
    interjection: a worker loads its history when it claims a session, so a
    message appended while it is mid-turn would sit unread until the next turn.
    Surfacing a 409 the UI can act on (keep the composer disabled while
    `running`) is honest; silently accepting a message that may never be seen
    is not.
    """
