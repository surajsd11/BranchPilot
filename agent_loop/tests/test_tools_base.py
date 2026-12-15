"""tools/base.truncate_for_model: head+tail truncation for large shell
output, so nothing gets silently reduced to a plain head-cut that would
throw away the part of the output that usually matters most (the actual
error/result at the end)."""

from app.tools.base import (
    _TRUNCATE_HEAD_CHARS,
    _TRUNCATE_TAIL_CHARS,
    truncate_for_model,
)


def test_short_text_passes_through_unchanged():
    text = "all good\n"
    assert truncate_for_model(text) == text


def test_text_at_exactly_the_threshold_passes_through_unchanged():
    text = "a" * (_TRUNCATE_HEAD_CHARS + _TRUNCATE_TAIL_CHARS)
    assert truncate_for_model(text) == text


def test_long_text_keeps_head_and_tail_and_marks_the_omission():
    head = "START" * 1000
    tail = "END" * 1000
    omitted_middle = "x" * 5000
    text = head + omitted_middle + tail

    result = truncate_for_model(text)

    assert result.startswith(head[:_TRUNCATE_HEAD_CHARS])
    assert result.endswith(tail[-_TRUNCATE_TAIL_CHARS:])
    assert "characters omitted" in result
    assert "truncated for context size, not what actually ran" in result


def test_long_text_never_silently_drops_the_omission_marker():
    text = "y" * (_TRUNCATE_HEAD_CHARS + _TRUNCATE_TAIL_CHARS + 1)

    result = truncate_for_model(text)

    total_chars = len(text)
    expected_omitted = total_chars - _TRUNCATE_HEAD_CHARS - _TRUNCATE_TAIL_CHARS
    assert f"[{expected_omitted} characters omitted" in result
