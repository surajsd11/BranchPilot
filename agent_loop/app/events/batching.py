"""
Delta batching (claude/NewArchitecture.md §6.3).

Today `SessionWorker` publishes one Redis message per token chunk
(`session_worker.py`'s `if event.text_delta:`) and one per stdout chunk from
E2B (`tools/shell.py`'s `_stdout`/`_stderr`). That is ~40 msg/s for an active
session, and Redis fails on its **single-threaded command loop**, not on
bandwidth: every PUBLISH costs a parse, a channel lookup and a walk of the
subscriber list, and that cost is paid per *command*, not per byte. Coalescing
the same bytes into a tenth as many commands is close to a tenth of the work.

Three rules make this invisible to the reader:

1. **Flush the first delta of a turn immediately.** Time-to-first-token is the
   perceptually critical moment -- "did it start?" -- and it is the one thing
   batching could plausibly hurt. After that, chunks are indistinguishable.
2. **Different windows for different content.** Text is being read by a human;
   a scrolling build log is not. A browser also cannot repaint faster than its
   display refresh (~16ms), so publishing more often than that is invisible by
   construction.
3. **Never batch discrete state transitions.** `tool_call`, `message_complete`,
   `done` and friends are one-per-turn events the UI *reacts* to -- delaying
   them delays a spinner stopping or a PR link appearing, for no traffic
   saving worth having.

Ordering is preserved absolutely: an immediate event flushes everything
buffered before it goes out, so a `message_complete` can never overtake the
tail of the text it seals.
"""

import asyncio
import logging
import uuid
from typing import Final

from app.events.publisher import EventPublisher

logger = logging.getLogger(__name__)

# Comfortably above a browser's repaint interval, comfortably below the
# threshold where a reader perceives chunking rather than streaming.
TEXT_WINDOW: Final = 0.05
# Nobody reads a build log live, and this is the firehose.
SHELL_WINDOW: Final = 0.25

_WINDOWS: Final = {"text_delta": TEXT_WINDOW, "shell_output": SHELL_WINDOW}


def _buffer_key(event: dict) -> tuple:
    """Deltas only merge when they belong to the same logical stream --
    concatenating two different shells' stdout would interleave them into
    nonsense."""
    if event["type"] == "shell_output":
        return ("shell_output", event.get("shell_id"), event.get("stream"))
    return ("text_delta",)


class BatchingEventPublisher:
    """Drop-in for `EventPublisher` -- same `publish(session_id, event)`
    surface, so nothing upstream has to know this exists."""

    def __init__(
        self,
        inner: EventPublisher,
        *,
        text_window: float = TEXT_WINDOW,
        shell_window: float = SHELL_WINDOW,
    ) -> None:
        self._inner = inner
        self._windows = {"text_delta": text_window, "shell_output": shell_window}
        # session -> ordered {buffer_key: merged event}. Insertion order is the
        # flush order, which is what keeps a turn's output in sequence.
        self._buffers: dict[uuid.UUID, dict[tuple, dict]] = {}
        self._flush_tasks: dict[uuid.UUID, asyncio.Task] = {}
        self._seen_first: set[uuid.UUID] = set()

    async def publish(self, session_id: uuid.UUID, event: dict) -> None:
        window = self._windows.get(event.get("type"))
        if window is None:
            # A discrete state transition: everything buffered must precede it.
            await self.flush(session_id)
            await self._inner.publish(session_id, event)
            return

        if session_id not in self._seen_first:
            # Rule 1 -- never make the user wait to see the response begin.
            self._seen_first.add(session_id)
            await self._inner.publish(session_id, event)
            return

        buffers = self._buffers.setdefault(session_id, {})
        key = _buffer_key(event)
        existing = buffers.get(key)
        if existing is None:
            buffers[key] = dict(event)
        elif key[0] == "shell_output":
            existing["chunk"] += event["chunk"]
        else:
            existing["text"] += event["text"]

        self._schedule_flush(session_id, window)

    def _schedule_flush(self, session_id: uuid.UUID, window: float) -> None:
        if session_id in self._flush_tasks:
            return
        task = asyncio.create_task(self._flush_after(session_id, window))
        # Strong reference: `create_task` keeps only a weak one, and a reaped
        # flush task would silently strand a turn's last few deltas.
        self._flush_tasks[session_id] = task
        task.add_done_callback(lambda _t, sid=session_id: self._flush_tasks.pop(sid, None))

    async def _flush_after(self, session_id: uuid.UUID, window: float) -> None:
        try:
            await asyncio.sleep(window)
            await self.flush(session_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("failed to flush batched events for session %s", session_id)

    async def flush(self, session_id: uuid.UUID) -> None:
        """Publish everything buffered for this session, in arrival order."""
        buffers = self._buffers.pop(session_id, None)
        if not buffers:
            return
        for event in buffers.values():
            await self._inner.publish(session_id, event)

    async def end_turn(self, session_id: uuid.UUID) -> None:
        """Flush and reset the first-delta latch, so the *next* turn also gets
        an immediate first token rather than waiting a window."""
        await self.flush(session_id)
        self._seen_first.discard(session_id)

    async def aclose(self, session_id: uuid.UUID) -> None:
        task = self._flush_tasks.pop(session_id, None)
        if task is not None:
            task.cancel()
        await self.flush(session_id)
        self._seen_first.discard(session_id)
