"""
Backend -> Agent Loop, reduced to the live-workspace reads.

This module used to hold the entire routing layer: an instance registry in
Redis, a least-loaded pick for new sessions, and an owner lookup so a message
could be POSTed to the one process holding that session's in-memory queue.
All of it is gone (claude/NewArchitecture.md §5.1) -- backend appends to the
durable log and marks the session `runnable`, and whichever worker claims it
next picks it up.

What is left needs the *sandbox handle*, which genuinely only exists in the
process currently running the session. So the owner lookup survives in one
place, reading `sessions.owner_id` joined to `workers.url` -- the same row the
claim and fencing paths use, so there is no second store to disagree with, and
it joins on `owner_epoch` too so a row naming a previous incarnation of the
same machine resolves to nothing.
"""

import uuid

import httpx
from cloudagent_core.db.session import db_session_scope
from cloudagent_core.logging import correlation_headers
from sqlalchemy import text

from app.exceptions import FileNotFoundOnSandbox, SessionNotActive

class AgentLoopClient:
    """The only thing backend still calls Agent Loop for: the pull-only
    live-workspace proxies (file tree, file content, diffs).

    Everything else this class used to do is gone
    (claude/NewArchitecture.md §5.1). There is no `start_session`, no
    `send_message`, no `resume_session`, no instance registry, no
    least-loaded pick, and no `SessionNotActive -> resume -> refuse` ladder --
    because nothing addresses anything any more. Backend appends to the durable
    log and marks a session `runnable`; whichever worker claims it next picks
    it up.

    These five methods survive because they are genuinely different: they need
    the *sandbox handle*, which only lives in the process currently running the
    session. So this is the one remaining place anything is addressed, and it
    is deliberately off the critical path -- if the lookup misses, the
    workspace panel degrades and nothing else does.
    """

    def __init__(self, session_factory, shared_secret: str, http: httpx.AsyncClient) -> None:
        self._session_factory = session_factory
        # Service-to-service auth, deliberately separate from user auth (the
        # session cookie) and from GitHub tokens. See NFR-4.
        self._secret = shared_secret
        self._http = http

    async def _owner_base_url(self, session_id: uuid.UUID) -> str:
        """Resolve the worker currently holding this session's sandbox.

        Reads the same `sessions` row that the claim and fencing paths use, so
        there is no second store to disagree with -- and joins on `owner_epoch`
        as well as `owner_id`, so a stale row naming a *previous* incarnation
        of the same machine resolves to nothing rather than to a process that
        no longer owns the session.
        """
        async with db_session_scope(self._session_factory) as db:
            result = await db.execute(
                text(
                    """
                    SELECT w.url
                      FROM sessions s
                      JOIN workers w
                        ON w.id = s.owner_id AND w.epoch = s.owner_epoch
                     WHERE s.id = :session_id
                       AND s.lease_until > now()
                    """
                ),
                {"session_id": session_id},
            )
            url = result.scalar_one_or_none()
        if not url:
            raise SessionNotActive(f"session {session_id} has no live worker to serve workspace reads")
        return url.rstrip("/")

    async def list_files(self, session_id: uuid.UUID) -> list[str]:
        base_url = await self._owner_base_url(session_id)
        response = await self._http.get(
            f"{base_url}/internal/sessions/{session_id}/files", headers={"X-Internal-Secret": self._secret, **correlation_headers()}
        )
        response.raise_for_status()
        return response.json()["paths"]

    async def read_file(self, session_id: uuid.UUID, path: str) -> str:
        base_url = await self._owner_base_url(session_id)
        response = await self._http.get(
            f"{base_url}/internal/sessions/{session_id}/files/content",
            params={"path": path},
            headers={"X-Internal-Secret": self._secret, **correlation_headers()},
        )
        if response.status_code == 404:
            raise FileNotFoundOnSandbox(path)
        response.raise_for_status()
        return response.json()["content"]

    async def file_original(self, session_id: uuid.UUID, path: str) -> str:
        base_url = await self._owner_base_url(session_id)
        response = await self._http.get(
            f"{base_url}/internal/sessions/{session_id}/files/original",
            params={"path": path},
            headers={"X-Internal-Secret": self._secret, **correlation_headers()},
        )
        response.raise_for_status()
        return response.json()["content"]

    async def file_diff(self, session_id: uuid.UUID, path: str) -> str:
        base_url = await self._owner_base_url(session_id)
        response = await self._http.get(
            f"{base_url}/internal/sessions/{session_id}/files/diff",
            params={"path": path},
            headers={"X-Internal-Secret": self._secret, **correlation_headers()},
        )
        response.raise_for_status()
        return response.json()["diff"]

    async def cumulative_diff(self, session_id: uuid.UUID) -> str:
        base_url = await self._owner_base_url(session_id)
        response = await self._http.get(
            f"{base_url}/internal/sessions/{session_id}/diff", headers={"X-Internal-Secret": self._secret, **correlation_headers()}
        )
        response.raise_for_status()
        return response.json()["diff"]
