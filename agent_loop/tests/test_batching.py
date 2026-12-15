"""
Delta batching (claude/NewArchitecture.md §6.3).

The interesting assertions are not "fewer messages" -- that is arithmetic --
but the three rules that keep the saving invisible to a reader: the first
token still arrives immediately, discrete state transitions are never delayed,
and nothing is ever reordered.
"""

import asyncio
import uuid

from app.events.batching import BatchingEventPublisher


class _RecordingPublisher:
    def __init__(self) -> None:
        self.published: list[dict] = []

    async def publish(self, session_id: uuid.UUID, event: dict) -> None:
        self.published.append(event)


def _batcher(**kwargs) -> tuple[BatchingEventPublisher, _RecordingPublisher]:
    inner = _RecordingPublisher()
    return BatchingEventPublisher(inner, text_window=0.02, shell_window=0.02, **kwargs), inner


async def test_the_first_delta_of_a_turn_goes_out_immediately():
    """Time-to-first-token is the one thing batching could plausibly hurt, and
    the one moment a reader actually notices."""
    batcher, inner = _batcher()
    session_id = uuid.uuid4()

    await batcher.publish(session_id, {"type": "text_delta", "text": "H"})

    assert inner.published == [{"type": "text_delta", "text": "H"}]


async def test_subsequent_deltas_are_coalesced_into_one_message():
    batcher, inner = _batcher()
    session_id = uuid.uuid4()

    for chunk in "Hello world":
        await batcher.publish(session_id, {"type": "text_delta", "text": chunk})
    await asyncio.sleep(0.05)

    assert len(inner.published) == 2, "one immediate first token, then one batch"
    assert inner.published[0]["text"] == "H"
    assert inner.published[1]["text"] == "ello world"


async def test_discrete_events_are_never_delayed_and_never_reordered():
    """A `message_complete` that overtook the tail of its own text would seal a
    bubble missing its last words."""
    batcher, inner = _batcher()
    session_id = uuid.uuid4()

    await batcher.publish(session_id, {"type": "text_delta", "text": "first"})  # immediate
    await batcher.publish(session_id, {"type": "text_delta", "text": " and"})  # buffered
    await batcher.publish(session_id, {"type": "text_delta", "text": " more"})  # buffered
    await batcher.publish(session_id, {"type": "message_complete"})

    assert [e["type"] for e in inner.published] == ["text_delta", "text_delta", "message_complete"]
    assert inner.published[1]["text"] == " and more", "buffered text must be flushed ahead of the boundary"


async def test_tool_call_status_is_not_batched():
    batcher, inner = _batcher()
    session_id = uuid.uuid4()

    await batcher.publish(session_id, {"type": "tool_call", "id": "t1", "status": "running"})
    assert inner.published == [{"type": "tool_call", "id": "t1", "status": "running"}]


async def test_separate_shells_and_streams_never_merge():
    """Concatenating two shells' stdout would interleave them into nonsense."""
    batcher, inner = _batcher()
    session_id = uuid.uuid4()

    await batcher.publish(session_id, {"type": "shell_output", "shell_id": "a", "stream": "stdout", "chunk": "1"})
    for chunk, shell, stream in (("2", "a", "stdout"), ("x", "b", "stdout"), ("e", "a", "stderr")):
        await batcher.publish(
            session_id, {"type": "shell_output", "shell_id": shell, "stream": stream, "chunk": chunk}
        )
    await asyncio.sleep(0.05)

    batched = [e for e in inner.published[1:]]
    by_key = {(e["shell_id"], e["stream"]): e["chunk"] for e in batched}
    assert by_key == {("a", "stdout"): "2", ("b", "stdout"): "x", ("a", "stderr"): "e"}


async def test_each_turn_gets_its_own_immediate_first_token():
    batcher, inner = _batcher()
    session_id = uuid.uuid4()

    await batcher.publish(session_id, {"type": "text_delta", "text": "one"})
    await batcher.end_turn(session_id)
    await batcher.publish(session_id, {"type": "text_delta", "text": "two"})

    assert [e["text"] for e in inner.published] == ["one", "two"]


async def test_sessions_do_not_share_buffers():
    batcher, inner = _batcher()
    a, b = uuid.uuid4(), uuid.uuid4()

    await batcher.publish(a, {"type": "text_delta", "text": "a1"})
    await batcher.publish(b, {"type": "text_delta", "text": "b1"})
    await batcher.publish(a, {"type": "text_delta", "text": "a2"})
    await batcher.publish(b, {"type": "text_delta", "text": "b2"})
    await asyncio.sleep(0.05)

    assert [e["text"] for e in inner.published] == ["a1", "b1", "a2", "b2"]


async def test_aclose_flushes_what_is_pending():
    """A turn ending must not strand its last window of text in memory."""
    batcher, inner = _batcher()
    session_id = uuid.uuid4()

    await batcher.publish(session_id, {"type": "text_delta", "text": "first"})
    await batcher.publish(session_id, {"type": "text_delta", "text": " tail"})
    await batcher.aclose(session_id)

    assert [e["text"] for e in inner.published] == ["first", " tail"]
