"""cloudagent_core.logging: correlation-id propagation, JSON formatting,
and regression tests for the two real bugs found and fixed on 2026-08-22
(see claude/progress/Aug22.md) -- both are load-bearing enough that a
silent reintroduction should fail a test, not wait to be noticed again in
Axiom.
"""

import json
import logging
import logging.handlers
import sys

import httpx
import pytest
from cloudagent_core.logging import (
    CORRELATION_ID_HEADER,
    GITHUB_LOGIN_HEADER,
    _AxiomIngestHandler,
    _CorrelationFilter,
    _JsonFormatter,
    _RawQueueHandler,
    bind_context,
    configure_logging,
    correlation_headers,
    reset_context,
)


@pytest.fixture(autouse=True)
def _restore_root_logger_state():
    """`configure_logging` mutates the real root logger (clears/replaces
    handlers, touches httpx/httpcore's levels) -- restore all of it after
    every test in this file so tests don't bleed into each other or into
    the rest of the suite."""
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    original_httpx_level = logging.getLogger("httpx").level
    original_httpcore_level = logging.getLogger("httpcore").level
    yield
    for handler in root.handlers:
        handler.close()
    root.handlers = original_handlers
    root.setLevel(original_level)
    logging.getLogger("httpx").setLevel(original_httpx_level)
    logging.getLogger("httpcore").setLevel(original_httpcore_level)


# --- correlation context propagation -----------------------------------


def test_bind_and_reset_context_roundtrips_through_the_correlation_filter():
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "msg", (), None)
    filter_ = _CorrelationFilter()

    tokens = bind_context("session-123", "octocat")
    try:
        filter_.filter(record)
        assert record.correlation_id == "session-123"
        assert record.github_login == "octocat"
    finally:
        reset_context(tokens)

    unbound_record = logging.LogRecord("test", logging.INFO, __file__, 1, "msg", (), None)
    filter_.filter(unbound_record)
    assert unbound_record.correlation_id == "-"
    assert unbound_record.github_login == "-"


def test_correlation_headers_omits_unbound_values():
    tokens = bind_context("session-123", None)
    try:
        headers = correlation_headers()
    finally:
        reset_context(tokens)

    assert headers == {CORRELATION_ID_HEADER: "session-123"}
    assert GITHUB_LOGIN_HEADER not in headers


def test_correlation_headers_empty_when_nothing_bound():
    assert correlation_headers() == {}


# --- _JsonFormatter -------------------------------------------------------


def test_json_formatter_includes_exception_info_and_extra_fields():
    formatter = _JsonFormatter("test-service")
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.LogRecord(
            "test", logging.ERROR, __file__, 1, "something failed", (), sys.exc_info()
        )
    record.http_method = "POST"

    payload = json.loads(formatter.format(record))

    assert payload["service"] == "test-service"
    assert payload["message"] == "something failed"
    assert payload["http_method"] == "POST"
    assert "ValueError: boom" in payload["exception"]


# --- Bug #1 (2026-08-22): QueueHandler.prepare() destroying exc_info ------


def test_raw_queue_handler_passes_the_record_through_untouched():
    """Regression test: stdlib `QueueHandler.prepare()` renders the record
    to a plain string and clears `exc_info`/`args`, which would silently
    destroy the structured exception info `_JsonFormatter` needs once the
    record reaches QueueListener's thread. `_RawQueueHandler` must hand
    back the exact same record, exc_info intact."""
    try:
        raise RuntimeError("queued failure")
    except RuntimeError:
        record = logging.LogRecord(
            "test", logging.ERROR, __file__, 1, "op failed: %s", ("detail",), sys.exc_info()
        )

    handler = _RawQueueHandler(__import__("queue").Queue(-1))
    prepared = handler.prepare(record)

    assert prepared is record
    assert prepared.exc_info is not None
    assert prepared.getMessage() == "op failed: detail"


# --- Bug #2 (2026-08-22): httpx/httpcore self-logging feedback loop -------


def test_configure_logging_silences_httpx_and_httpcore_loggers():
    """Regression test: without this, every Axiom ingest POST logs an INFO
    line via httpx's own request logging, which gets queued and shipped as
    another log, forever. `configure_logging` must always raise
    httpx/httpcore's level above INFO, even when Axiom shipping itself is
    off (httpx is used elsewhere in both services too)."""
    configure_logging("test-service", axiom_token=None, axiom_dataset="unused")

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING


def test_configure_logging_without_axiom_token_only_adds_stdout_handler():
    configure_logging("test-service", axiom_token=None, axiom_dataset="unused")

    root = logging.getLogger()
    assert len(root.handlers) == 1
    assert isinstance(root.handlers[0], logging.StreamHandler)


def test_configure_logging_with_axiom_token_wires_a_queue_handler(monkeypatch):
    created_listeners = []
    real_listener_cls = logging.handlers.QueueListener

    class _TrackingListener(real_listener_cls):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created_listeners.append(self)

    monkeypatch.setattr(logging.handlers, "QueueListener", _TrackingListener)

    configure_logging("test-service", axiom_token="fake-token", axiom_dataset="unused")

    root = logging.getLogger()
    assert any(isinstance(h, _RawQueueHandler) for h in root.handlers)
    assert len(created_listeners) == 1

    created_listeners[0].stop()


# --- _AxiomIngestHandler ---------------------------------------------------


def test_axiom_ingest_handler_posts_the_formatted_record():
    captured = {}

    def handler_fn(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["authorization"] = request.headers["authorization"]
        captured["body"] = request.read()
        return httpx.Response(200)

    handler = _AxiomIngestHandler(token="fake-token", dataset="my-dataset")
    handler._client = httpx.Client(
        headers={"Authorization": "Bearer fake-token", "Content-Type": "application/json"},
        transport=httpx.MockTransport(handler_fn),
    )
    handler.setFormatter(_JsonFormatter("test-service"))

    record = logging.LogRecord("test", logging.INFO, __file__, 1, "shipped", (), None)
    handler.emit(record)

    assert captured["url"] == "https://api.axiom.co/v1/datasets/my-dataset/ingest"
    assert captured["authorization"] == "Bearer fake-token"
    body = json.loads(captured["body"])
    assert body[0]["message"] == "shipped"


def test_axiom_ingest_handler_swallows_a_failed_post_instead_of_raising(capsys):
    def handler_fn(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down")

    handler = _AxiomIngestHandler(token="fake-token", dataset="my-dataset")
    handler._client = httpx.Client(transport=httpx.MockTransport(handler_fn))
    handler.setFormatter(_JsonFormatter("test-service"))

    record = logging.LogRecord("test", logging.INFO, __file__, 1, "shipped", (), None)
    handler.emit(record)  # must not raise -- a broken logging pipe can't take the app down

    assert "network down" in capsys.readouterr().err
