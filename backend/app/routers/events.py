"""Live progress via SSE: FR-10. See flow 05 in .Arch/backend-class-map.html
-- this endpoint holds the HTTP connection open and streams a session's
events for as long as the browser tab stays on the page.

Now backed by `events/sse.py` + `events/session_broker.py` rather than a
per-stream Redis subscription (claude/NewArchitecture.md §6). Two changes that
matter here: the stream backfills from the durable `events` log using the
browser's `Last-Event-ID` before switching to the live tail, so a reconnect no
longer silently loses whatever was published during the gap; and every stream
on this process shares one multiplexed Redis subscriber connection instead of
holding its own.

Deliberately does NOT use `Depends(get_approved_user)`/`Depends(get_session_service)`
here (claude/bugs/bug.md #5) -- both are backed by `Depends(get_db)`, and FastAPI
only tears a route's dependencies down once the response is fully sent, which for
a `StreamingResponse` means "once the stream itself ends." That would pin a pooled
DB connection for as long as the browser tab stays open, for a check that only
ever needs it for a few milliseconds. Instead, `_authorize_stream` below runs the
same checks inline, inside one explicitly short-lived `db_session_scope`, opened
and closed *before* the `StreamingResponse` is ever constructed.
"""

import uuid

from cloudagent_core.db.session import db_session_scope
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from app.dependencies import get_session_broker
from app.events.session_broker import SessionBroker
from app.events.sse import parse_last_event_id, stream_session_events
from app.exceptions import PermissionDenied
from app.repositories.session_repository import SessionRepository
from app.repositories.user_repository import UserRepository

router = APIRouter(prefix="/api/sessions", tags=["events"])


async def _authorize_stream(request: Request, session_id: uuid.UUID) -> None:
    """Same checks `get_approved_user` + `SessionService.get_session` run for
    every other route -- reimplemented inline (not via those `Depends()`
    chains) so the DB session backing them is guaranteed closed before this
    function returns, not held for the SSE stream's lifetime. See module
    docstring."""
    raw_user_id = request.session.get("user_id")
    if raw_user_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="not authenticated")

    async with db_session_scope(request.app.state.session_factory) as db:
        user = await UserRepository(db).get(uuid.UUID(raw_user_id))
        if user is None:
            # Cookie is valid but no longer points at a real user -- same
            # treatment as get_current_user's identical check.
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="not authenticated")
        if not user.approved:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="pending approval")

        session = await SessionRepository(db).get(session_id)
        if session is None or session.user_id != user.id:
            # Same PermissionDenied every other session route raises for
            # this case (-> 404 via main.py's handler) -- a user can't open
            # a live stream for a session that isn't theirs just because
            # they guessed/enumerated a UUID.
            raise PermissionDenied(f"session {session_id} not accessible to user {user.id}")


@router.get("/{session_id}/events")
async def stream_events(
    session_id: uuid.UUID,
    request: Request,
    broker: SessionBroker = Depends(get_session_broker),
) -> StreamingResponse:
    await _authorize_stream(request, session_id)

    # `EventSource` resends this automatically on reconnect, carrying the last
    # `id:` we emitted. It is what turns a dropped connection from a silent
    # hole in the transcript into a replayable gap. Junk or missing means
    # "replay from the start" -- see claude/NewArchitecture.md §6.2.
    last_event_id = parse_last_event_id(request.headers.get("last-event-id"))

    return StreamingResponse(
        stream_session_events(broker, request.app.state.session_factory, session_id, last_event_id),
        media_type="text/event-stream",
        headers={
            # Prevents any intermediate proxy (or the browser itself)
            # from buffering the stream -- without this, "live" progress
            # can arrive in delayed batches instead of as it happens.
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
