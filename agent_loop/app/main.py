"""
The FastAPI application entrypoint for Agent Loop. Run it locally with:

    uv run --package cloudagent-agent-loop uvicorn app.main:app --reload --port 8001

Mirrors backend/app/main.py's shape (process-lifetime setup in
`lifespan`, router registration, health check) with two things backend
doesn't need: picking the concrete `LLMPort` adapter (§4.4 -- the one
`if` anywhere in this codebase that branches on LLM provider), and
starting the two background loops that make multi-instance operation real
rather than assumed -- this worker's heartbeat and its claim poll
(claude/NewArchitecture.md §5.2.1, §5.3).

Note what is *not* here any more: no instance registry, no public URL, no
crash-recovery sweep. Nothing addresses this process, so nothing needs to
discover it; and a crashed worker's sessions are reclaimed by the ordinary
claim query the moment their lease lapses, so there is nothing to sweep.
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from cloudagent_core.db.session import create_engine, create_session_factory, db_session_scope
from cloudagent_core.github_app import GithubApp
from cloudagent_core.logging import (
    CORRELATION_ID_HEADER,
    GITHUB_LOGIN_HEADER,
    bind_context,
    configure_logging,
    reset_context,
)
from fastapi import FastAPI
from redis.asyncio import Redis

from app.config import get_settings
from app.events.publisher import EventPublisher
from app.llm.anthropic_client import AnthropicClient
from app.llm.azure_openai_client import AzureOpenAIClient
from app.llm.llama_client import LlamaClient
from app.exceptions import SessionFenced
from app.loop.factory import SessionWorkerFactory
from app.loop.coordinator import WorkerCoordinator
from app.loop.worker_registry import WorkerRegistry
from app.repositories.coordination_repository import CoordinationRepository
from app.routers import internal

logger = logging.getLogger(__name__)


def _resolve_public_url(override: str) -> str:
    """Where *this* process can be reached, recorded on the `workers` row.

    Used only by backend's live-workspace proxies, which genuinely need the
    process holding the sandbox handle. Nothing on the session's critical path
    reads it.
    """
    machine_id = os.environ.get("FLY_MACHINE_ID")
    app_name = os.environ.get("FLY_APP_NAME")
    if machine_id and app_name:
        return f"http://{machine_id}.vm.{app_name}.internal:8001"
    return override


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()

    engine = create_engine(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
    )
    session_factory = create_session_factory(engine)
    redis = Redis.from_url(settings.redis_url)
    github_app = GithubApp(settings.github_app_id, settings.github_app_private_key_path)
    events = EventPublisher(redis)

    # The one place anything branches on LLM provider (§4.4) -- every
    # caller downstream of this depends only on LLMPort.
    if settings.llm_provider == "anthropic":
        if not settings.anthropic_api_key:
            raise RuntimeError("LLM_PROVIDER=anthropic requires ANTHROPIC_API_KEY")
        llm = AnthropicClient(settings.anthropic_api_key, settings.anthropic_model, settings.anthropic_max_tokens)
    elif settings.llm_provider == "azure_openai":
        if not (settings.azure_openai_api_key and settings.azure_openai_endpoint and settings.azure_openai_deployment):
            raise RuntimeError(
                "LLM_PROVIDER=azure_openai requires AZURE_OPENAI_API_KEY, AZURE_OPENAI_ENDPOINT, "
                "and AZURE_OPENAI_DEPLOYMENT"
            )
        llm = AzureOpenAIClient(
            settings.azure_openai_api_key,
            settings.azure_openai_endpoint,
            settings.azure_openai_deployment,
            settings.azure_openai_api_version,
            settings.azure_openai_max_tokens,
        )
    else:
        if not settings.llama_api_key:
            raise RuntimeError("LLM_PROVIDER=llama requires LLAMA_API_KEY")
        llm = LlamaClient(
            settings.llama_api_key, settings.llama_base_url, settings.llama_model, settings.llama_max_tokens
        )

    worker_registry = WorkerRegistry()
    worker_factory = SessionWorkerFactory(
        session_factory,
        llm,
        events,
        github_app,
        settings.e2b_api_key,
        settings.e2b_sandbox_template,
        settings.verification_max_attempts,
    )

    async def run_session(claimed, worker_id: str, epoch: int) -> None:
        """Drive one claimed session from start to rest.

        Always `rehydrate` rather than branching on new-vs-resumed. There is no
        "start" path any more: backend appends the first user message to the
        log and marks the session `runnable` exactly like every follow-up, so a
        brand-new session and a taken-over one are the same thing to us -- load
        history, run, release. `rehydrate` already reconnects to the session's
        last sandbox and provisions a fresh one if that fails, which covers
        both cases without a second code path.

        The one thing that *is* different for a never-started session is that
        its working branch does not exist yet, and `SessionWorker.run` decides
        that from `sessions.base_commit` rather than from anything we pass in.
        """
        if claimed.is_takeover:
            # A takeover means a worker stopped heartbeating -- a failure, not
            # a normal path. Logged at warning on purpose: if these are not
            # rare, either the lease is too short for our real turn lengths or
            # workers are unhealthy, and §13's fencing-rejection metric is the
            # thing to go and look at.
            logger.warning(
                "session %s taken over from %s, which stopped heartbeating",
                claimed.session_id,
                claimed.previous_owner,
            )
        worker = await worker_factory.rehydrate(claimed.session_id, worker_id=worker_id, epoch=epoch)
        worker_registry.register(claimed.session_id, worker)
        try:
            resting_status = await worker.run()
        except SessionFenced:
            # Someone else owns this session now. Do not release it and do not
            # tear its sandbox down -- both belong to the new owner.
            return
        finally:
            worker_registry.unregister(claimed.session_id)

        async with db_session_scope(session_factory) as db:
            await CoordinationRepository(db).release(claimed.session_id, worker_id, epoch, resting_status)
        # A blocked session keeps its sandbox paused rather than destroyed:
        # answering the agent's question is the single most common interaction
        # in the product, and making that path pay a full rebuild would be the
        # most-felt latency in the system (§5.5).
        if resting_status != "blocked":
            await worker.teardown_sandbox()

    coordinator = WorkerCoordinator(
        session_factory,
        run_session,
        public_url=_resolve_public_url(settings.agent_loop_public_url),
        lease_seconds=settings.session_lease_seconds,
        max_concurrent_sessions=settings.max_concurrent_sessions,
    )

    app.state.session_factory = session_factory
    app.state.redis = redis
    app.state.github_app = github_app
    app.state.llm = llm
    app.state.worker_registry = worker_registry
    app.state.worker_factory = worker_factory
    app.state.coordinator = coordinator

    # Bump our epoch and free whatever our previous incarnation held, *before*
    # starting either loop -- so a fast restart reclaims its own sessions
    # immediately instead of waiting out their leases (§5.3.1).
    await coordinator.register()
    heartbeat_task = asyncio.create_task(coordinator.heartbeat_loop())
    claim_task = asyncio.create_task(coordinator.claim_loop())

    yield  # the application serves requests while suspended here

    await coordinator.halt()
    heartbeat_task.cancel()
    claim_task.cancel()
    await coordinator.retire()
    await redis.aclose()
    await engine.dispose()


class CorrelationMiddleware:
    """Binds the correlation id / GitHub login that backend's own
    AgentLoopClient (backend/app/clients/agent_loop_client.py) already
    computed and forwarded as headers, so both services' log lines for
    one transaction carry the identical value -- see
    cloudagent_core.logging's module docstring for the full design. No
    entry log here (unlike backend's CorrelationMiddleware): Agent Loop's
    endpoints are internal-only, backend already logged the one
    user-facing "request received" line for this transaction.

    Plain ASGI middleware, not BaseHTTPMiddleware -- consistent with
    backend's reasoning, even though Agent Loop's own endpoints aren't
    themselves streaming (BaseHTTPMiddleware's overhead just isn't needed
    here).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope["headers"])
        correlation_id = headers.get(CORRELATION_ID_HEADER.lower().encode())
        github_login = headers.get(GITHUB_LOGIN_HEADER.lower().encode())

        tokens = bind_context(
            correlation_id.decode() if correlation_id else None,
            github_login.decode() if github_login else None,
        )
        try:
            await self.app(scope, receive, send)
        finally:
            reset_context(tokens)


settings = get_settings()
configure_logging("agent-loop", settings.axiom_token, settings.axiom_dataset)

app = FastAPI(title="CloudAgent Agent Loop", lifespan=lifespan)
app.add_middleware(CorrelationMiddleware)

app.include_router(internal.router)


@app.get("/healthz")
async def health_check() -> dict:
    """Deliberately doesn't touch the DB/Redis/sandbox -- a liveness
    probe, not a readiness check, same reasoning as backend's own
    (NFR-16)."""
    return {"status": "ok"}
