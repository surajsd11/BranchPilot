"""Usage metadata stays provider-neutral through the agent loop."""

import logging
import uuid
from types import SimpleNamespace

import pytest

from app.llm.anthropic_client import AnthropicClient
from app.llm.openai_compatible import OpenAICompatibleClient
from app.llm.port import StreamEvent, TurnResult, Usage
from app.loop.session_worker import SessionWorker


def test_anthropic_turn_result_includes_provider_usage():
    message = SimpleNamespace(
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text="done")],
        usage=SimpleNamespace(input_tokens=123, output_tokens=45),
    )

    result = AnthropicClient._to_turn_result(message)

    assert result.usage == Usage(prompt_tokens=123, completion_tokens=45)


def test_openai_usage_translates_provider_fields():
    usage = SimpleNamespace(prompt_tokens=123, completion_tokens=45)

    assert OpenAICompatibleClient._to_usage(usage) == Usage(prompt_tokens=123, completion_tokens=45)


class _OpenAIClient:
    def __init__(self) -> None:
        self.kwargs: dict | None = None
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs):
        self.kwargs = kwargs

        async def stream():
            yield SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=123, completion_tokens=45),
                choices=[],
            )
            yield SimpleNamespace(
                usage=None,
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(content="done", tool_calls=[]),
                        finish_reason="stop",
                    )
                ],
            )

        return stream()


@pytest.mark.asyncio
async def test_openai_stream_omits_usage_option_for_generic_provider():
    provider = _OpenAIClient()
    client = OpenAICompatibleClient(provider, model="test", max_tokens=10)

    events = [event async for event in client.stream([], [], system="system")]

    assert "stream_options" not in provider.kwargs
    assert events[-1].turn_complete.usage == Usage(prompt_tokens=123, completion_tokens=45)


@pytest.mark.asyncio
async def test_openai_stream_requests_usage_only_when_provider_supports_it():
    provider = _OpenAIClient()
    client = OpenAICompatibleClient(provider, model="test", max_tokens=10, supports_stream_usage=True)

    events = [event async for event in client.stream([], [], system="system")]

    assert provider.kwargs["stream_options"] == {"include_usage": True}
    assert events[-1].turn_complete.usage == Usage(prompt_tokens=123, completion_tokens=45)


class _Events:
    def __init__(self) -> None:
        self.published: list[tuple[uuid.UUID, dict]] = []

    async def publish(self, session_id: uuid.UUID, event: dict) -> None:
        self.published.append((session_id, event))


@pytest.mark.asyncio
async def test_worker_reports_running_usage_total(caplog):
    caplog.set_level(logging.INFO)
    worker = SessionWorker.__new__(SessionWorker)
    worker.session_id = uuid.uuid4()
    worker._events = _Events()
    worker._prompt_tokens = 0
    worker._completion_tokens = 0

    await worker._report_usage(Usage(prompt_tokens=123, completion_tokens=45))
    await worker._report_usage(Usage(prompt_tokens=10, completion_tokens=5))

    assert worker._events.published == [
        (worker.session_id, {"type": "status", "kind": "usage", "text": "Token usage: 123 prompt + 45 completion tokens"}),
        (worker.session_id, {"type": "status", "kind": "usage", "text": "Token usage: 133 prompt + 50 completion tokens"}),
    ]
    assert "Token usage: 133 prompt + 50 completion tokens" in caplog.text


@pytest.mark.asyncio
async def test_history_compaction_reports_usage():
    worker = SessionWorker.__new__(SessionWorker)
    worker.session_id = uuid.uuid4()
    worker._events = _Events()
    worker._prompt_tokens = 0
    worker._completion_tokens = 0

    class _LLM:
        async def stream(self, *args, **kwargs):
            yield StreamEvent(
                turn_complete=TurnResult(
                    stop_reason="end_turn",
                    text="summary",
                    usage=Usage(prompt_tokens=200, completion_tokens=25),
                )
            )

    worker._llm = _LLM()

    assert await worker._summarize_history([]) == "summary"
    assert worker._events.published == [
        (worker.session_id, {"type": "status", "kind": "usage", "text": "Token usage: 200 prompt + 25 completion tokens"})
    ]


@pytest.mark.asyncio
async def test_worker_ignores_absent_usage():
    worker = SessionWorker.__new__(SessionWorker)
    worker.session_id = uuid.uuid4()
    worker._events = _Events()
    worker._prompt_tokens = 0
    worker._completion_tokens = 0

    await worker._report_usage(None)

    assert worker._events.published == []
    assert worker._prompt_tokens == 0
    assert worker._completion_tokens == 0
