"""
Agent Loop's internal API -- now only the pull-only live-workspace reads
(file tree, file content, original/diff, cumulative diff).

The three routes that used to live here -- `/start`, `/resume` and
`/messages` -- are gone (claude/NewArchitecture.md §5.1). Backend no longer
hands a session to a chosen instance or delivers a message to a specific
process: it appends to the durable log and marks the session `runnable`, and
whichever worker's claim poll gets there first picks it up. There is nothing
left to address, so there is nothing left to route.

What survives is genuinely different in kind. These endpoints need the
*sandbox handle*, which only exists in the process currently running the
session, so backend does still resolve an owner for them -- from
`sessions.owner_id` joined to `workers.url`, not from Redis. They are
deliberately off the critical path: if that lookup misses, the workspace panel
degrades and nothing else does.

Shared-secret auth is applied at the router level, so no handler repeats it.
"""

import uuid

from e2b import FileNotFoundException
from fastapi import APIRouter, Depends, HTTPException

from app.dependencies import get_worker_registry, verify_internal_secret
from app.exceptions import SandboxUnreachableError
from app.loop.session_worker import SessionWorker
from app.loop.worker_registry import WorkerRegistry

router = APIRouter(prefix="/internal/sessions", tags=["internal"], dependencies=[Depends(verify_internal_secret)])


def _get_active_worker(session_id: uuid.UUID, worker_registry: WorkerRegistry) -> SessionWorker:
    """Shared by every live-workspace-view endpoint below
    (claude/live-workspace-view-plan.md §3.2).

    A 404 here means the session is not running *on this process*. Backend
    resolves the owner from `sessions.owner_id` joined to `workers.url` before
    calling, so in practice that means the session has no live worker at all
    right now -- not that the request landed on the wrong instance.
    """
    worker = worker_registry.get(session_id)
    if worker is None:
        raise HTTPException(status_code=404, detail="session not active on this instance")
    return worker


# ---------------------------------------------------------------------
# Live workspace view -- pull-only file browsing/diffs (plan §2/§3).
# Never pushed over SSE; SessionWorker's `file_edit`/`shell_output`
# events only ever tell the frontend *that* something changed, these
# endpoints are what it calls to actually fetch content.
# ---------------------------------------------------------------------


@router.get("/{session_id}/files")
async def list_files(
    session_id: uuid.UUID,
    worker_registry: WorkerRegistry = Depends(get_worker_registry),
) -> dict:
    worker = _get_active_worker(session_id, worker_registry)
    try:
        paths = await worker.list_repo_files()
    except SandboxUnreachableError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"paths": paths}


@router.get("/{session_id}/files/content")
async def read_file_content(
    session_id: uuid.UUID,
    path: str,
    worker_registry: WorkerRegistry = Depends(get_worker_registry),
) -> dict:
    worker = _get_active_worker(session_id, worker_registry)
    try:
        content = await worker.read_repo_file(path)
    except FileNotFoundException as exc:
        raise HTTPException(status_code=404, detail=f"file not found: {path}") from exc
    except SandboxUnreachableError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"content": content}


@router.get("/{session_id}/files/original")
async def read_file_original(
    session_id: uuid.UUID,
    path: str,
    worker_registry: WorkerRegistry = Depends(get_worker_registry),
) -> dict:
    """The file's content as of HEAD -- the "before" half of Monaco's
    DiffEditor (claude/live-workspace-v2.md §4.1). Always empty-string
    rather than 404 for a path that's new since the last commit (see
    SessionWorker.file_content_at_ref) -- there's nothing exceptional
    about that case from this endpoint's point of view."""
    worker = _get_active_worker(session_id, worker_registry)
    try:
        content = await worker.file_content_at_ref(path)
    except SandboxUnreachableError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"content": content}


@router.get("/{session_id}/files/diff")
async def read_file_diff(
    session_id: uuid.UUID,
    path: str,
    worker_registry: WorkerRegistry = Depends(get_worker_registry),
) -> dict:
    worker = _get_active_worker(session_id, worker_registry)
    try:
        diff = await worker.file_diff(path)
    except SandboxUnreachableError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"diff": diff}


@router.get("/{session_id}/diff")
async def read_cumulative_diff(
    session_id: uuid.UUID,
    worker_registry: WorkerRegistry = Depends(get_worker_registry),
) -> dict:
    worker = _get_active_worker(session_id, worker_registry)
    try:
        diff = await worker.cumulative_diff()
    except SandboxUnreachableError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"diff": diff}
