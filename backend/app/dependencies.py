"""
Every FastAPI `Depends()` provider lives in this one file -- this is
backend's entire "DI container," and it's just plain functions, no
framework beyond FastAPI itself. Read it as a graph: routers depend on
service providers, which depend on repository/client providers, which
depend on `get_db`/`get_settings`/etc at the bottom.

FastAPI resolves this graph automatically per request and caches each
provider's result *within* that one request -- so five different
services all depending on `get_db` still share the exact same
`AsyncSession`, not five separate ones.

Process-lifetime objects (the DB engine, the Redis connection, the
shared httpx client) are deliberately NOT created here -- Depends()
providers run on every request, which would mean reopening a connection
pool per request. Instead they're created once in main.py's `lifespan`
and stashed on `app.state`; the provider functions below just reach into
`request.app.state` to hand them out.
"""

import uuid
from collections.abc import AsyncIterator

import httpx
from cloudagent_core.db.models import User
from cloudagent_core.db.session import db_session_scope
from cloudagent_core.github_app import GithubApp
from fastapi import Depends, HTTPException, Request, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.agent_loop_client import AgentLoopClient
from app.clients.github_client import GithubClient
from app.config import Settings, get_settings
from app.events.event_bus import EventBus
from app.events.session_broker import SessionBroker
from app.repositories.installation_repository import InstallationRepository
from app.repositories.event_repository import EventRepository
from app.repositories.message_repository import MessageRepository
from app.repositories.repo_repository import RepoRepository
from app.repositories.sandbox_repository import SandboxRepository
from app.repositories.session_repository import SessionRepository
from app.repositories.user_repository import UserRepository
from app.services.auth_service import AuthService
from app.services.github_service import GithubService
from app.services.lsp_service import LspService
from app.services.notification_service import NotificationService
from app.services.sandbox_orchestrator import SandboxOrchestrator
from app.services.session_service import SessionService

# ---------------------------------------------------------------------------
# Process-lifetime resources (created in main.py's lifespan, read from
# app.state here)
# ---------------------------------------------------------------------------


# Every provider below is `async def`, including the ones that only construct
# an object and could just as well be sync. That is deliberate and it is worth
# not undoing.
#
# FastAPI runs a *sync* `def` dependency through `anyio.to_thread.run_sync` --
# a real thread-pool dispatch, with the context switch and GIL handoff that
# implies. It does that because a sync dependency might block, and blocking the
# event loop would be worse. But none of these block: they build a repository
# or a client out of things already in memory. The thread hop buys nothing and
# costs a scheduling round trip *per dependency*, and this endpoint's graph is
# about fifteen deep (`get_session_service` -> repos -> clients -> settings).
#
# Measured on `GET /api/sessions`, converting these was worth roughly a third
# of the request. See the profile note in claude/NewArchitecture.md §16.

async def get_settings_dep() -> Settings:
    """`config.get_settings` is `@lru_cache`d, so it is effectively free -- but
    it is a *sync* callable, which means FastAPI dispatches it to a thread on
    every request that depends on it (and several dependencies here do). This
    wrapper keeps the caching and drops the thread hop. Same reasoning as the
    note above."""
    return get_settings()


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    async with db_session_scope(request.app.state.session_factory) as db:
        yield db


async def get_redis(request: Request) -> Redis:
    return request.app.state.redis


async def get_redis_pubsub(request: Request) -> Redis:
    """A separate client/pool from `get_redis` above, dedicated to SSE
    pub/sub subscriptions -- see main.py's lifespan and
    claude/bugs/bug.md #5 for why these can't share a connection budget."""
    return request.app.state.redis_pubsub


async def get_http_client(request: Request) -> httpx.AsyncClient:
    return request.app.state.http_client


async def get_github_app(request: Request) -> GithubApp:
    return request.app.state.github_app


# ---------------------------------------------------------------------------
# Repositories -- each just wraps `db` (one per DB aggregate)
# ---------------------------------------------------------------------------


async def get_user_repo(db: AsyncSession = Depends(get_db)) -> UserRepository:
    return UserRepository(db)


async def get_installation_repo(db: AsyncSession = Depends(get_db)) -> InstallationRepository:
    return InstallationRepository(db)


async def get_repo_repo(db: AsyncSession = Depends(get_db)) -> RepoRepository:
    return RepoRepository(db)


async def get_session_repo(db: AsyncSession = Depends(get_db)) -> SessionRepository:
    return SessionRepository(db)


async def get_sandbox_repo(db: AsyncSession = Depends(get_db)) -> SandboxRepository:
    return SandboxRepository(db)


async def get_event_repo(db: AsyncSession = Depends(get_db)) -> EventRepository:
    return EventRepository(db)


async def get_message_repo(db: AsyncSession = Depends(get_db)) -> MessageRepository:
    return MessageRepository(db)


# ---------------------------------------------------------------------------
# Clients / adapters
# ---------------------------------------------------------------------------


async def get_github_client(
    settings: Settings = Depends(get_settings_dep),
    http: httpx.AsyncClient = Depends(get_http_client),
) -> GithubClient:
    return GithubClient(settings.github_oauth_client_id, settings.github_oauth_client_secret, http)


async def get_agent_loop_client(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    http: httpx.AsyncClient = Depends(get_http_client),
) -> AgentLoopClient:
    # Postgres, not Redis: the owner lookup now reads the same `sessions` row
    # the claim and fencing paths use, so there is no second store to disagree
    # with. See AgentLoopClient's docstring for why this client still exists at
    # all (only the live-workspace proxies need to address a process).
    return AgentLoopClient(request.app.state.session_factory, settings.internal_shared_secret, http)


async def get_event_bus(redis: Redis = Depends(get_redis_pubsub)) -> EventBus:
    return EventBus(redis)


# ---------------------------------------------------------------------------
# Services -- the orchestration layer, wired from everything above
# ---------------------------------------------------------------------------



async def get_session_broker(request: Request) -> "SessionBroker":
    """The process-wide broker (claude/NewArchitecture.md §6.4).

    Deliberately a single object read off app.state rather than something
    constructed per request: its whole purpose is that one Redis subscriber
    connection serves every SSE stream on this process. Building one per
    request would reproduce exactly the one-connection-per-tab shape it
    replaces.
    """
    return request.app.state.session_broker

async def get_sandbox_orchestrator(
    settings: Settings = Depends(get_settings_dep),
    sandbox_repo: SandboxRepository = Depends(get_sandbox_repo),
) -> SandboxOrchestrator:
    return SandboxOrchestrator(sandbox_repo, settings.e2b_api_key, settings.e2b_sandbox_template)


async def get_lsp_service(
    settings: Settings = Depends(get_settings_dep),
    sandbox_repo: SandboxRepository = Depends(get_sandbox_repo),
    http: httpx.AsyncClient = Depends(get_http_client),
) -> LspService:
    return LspService(
        sandbox_repo,
        http,
        e2b_api_key=settings.e2b_api_key,
        master_secret=settings.internal_shared_secret,
        allowed_origins=[settings.frontend_base_url.rstrip("/")],
    )


async def get_notification_service(
    settings: Settings = Depends(get_settings_dep),
    http: httpx.AsyncClient = Depends(get_http_client),
) -> NotificationService:
    return NotificationService(http, settings.resend_api_key, settings.admin_notification_email)


async def get_auth_service(
    github_client: GithubClient = Depends(get_github_client),
    user_repo: UserRepository = Depends(get_user_repo),
    notification_service: NotificationService = Depends(get_notification_service),
    settings: Settings = Depends(get_settings_dep),
) -> AuthService:
    return AuthService(
        github_client,
        user_repo,
        notification_service,
        settings.admin_github_login,
        settings.backend_base_url,
        settings.session_secret_key,
    )


async def get_github_service(
    github_app: GithubApp = Depends(get_github_app),
    github_client: GithubClient = Depends(get_github_client),
    installation_repo: InstallationRepository = Depends(get_installation_repo),
    repo_repo: RepoRepository = Depends(get_repo_repo),
    settings: Settings = Depends(get_settings_dep),
) -> GithubService:
    return GithubService(
        github_app, github_client, installation_repo, repo_repo, settings.github_app_webhook_secret
    )


async def get_session_service(
    db: AsyncSession = Depends(get_db),
    session_repo: SessionRepository = Depends(get_session_repo),
    repo_repo: RepoRepository = Depends(get_repo_repo),
    event_repo: EventRepository = Depends(get_event_repo),
    sandbox_orchestrator: SandboxOrchestrator = Depends(get_sandbox_orchestrator),
    agent_loop_client: AgentLoopClient = Depends(get_agent_loop_client),
    github_app: GithubApp = Depends(get_github_app),
    github_client: GithubClient = Depends(get_github_client),
    settings: Settings = Depends(get_settings_dep),
) -> SessionService:
    return SessionService(
        db,
        session_repo,
        repo_repo,
        event_repo,
        sandbox_orchestrator,
        agent_loop_client,
        github_app,
        github_client,
        max_sessions_per_user=settings.max_sessions_per_user,
    )


# ---------------------------------------------------------------------------
# Auth dependency -- reads our own signed session cookie (Starlette's
# SessionMiddleware, registered in main.py), not anything GitHub issued.
# See Requirements/requirements.md NFR-2.
# ---------------------------------------------------------------------------


async def get_current_user(
    request: Request,
    user_repo: UserRepository = Depends(get_user_repo),
):
    # `request.session` is a plain dict-like object Starlette decodes
    # from the signed cookie on every request -- no DB lookup needed just
    # to read it. We only hit the DB once we need the actual User row.
    raw_user_id = request.session.get("user_id")
    if raw_user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="not authenticated")

    user = await user_repo.get(uuid.UUID(raw_user_id))
    if user is None:
        # The cookie is valid but no longer points at a real user (e.g.
        # the row was deleted) -- treat it the same as "not logged in"
        # rather than a 500.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="not authenticated")
    return user


async def get_approved_user(user: User = Depends(get_current_user)) -> User:
    """Same as `get_current_user`, plus the beta access gate -- use this
    (not `get_current_user`) for every route that actually does
    something, so a logged-in-but-unapproved account is stuck seeing
    nothing but its own pending status. `/me` and `/logout` stay on the
    plain `get_current_user` deliberately: a pending user still needs to
    be able to ask "am I approved yet?" and to log out."""
    if not user.approved:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="pending approval")
    return user
