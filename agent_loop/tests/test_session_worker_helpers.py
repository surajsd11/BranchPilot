"""Pure-function helpers from loop/session_worker.py -- no sandbox, LLM,
or DB needed. `_estimate_tokens` in particular gates the ~60k-token
history-compaction trigger (see claude/progress/Aug23.md's item 4), so an
overcounting or undercounting regression here would silently shift when
real sessions start compacting."""

from app.loop.session_worker import _estimate_tokens, _summarize


def test_summarize_passes_short_input_through_unchanged():
    assert _summarize({"path": "a.py"}) == str({"path": "a.py"})


def test_summarize_truncates_long_input_with_an_ellipsis():
    long_input = {"content": "x" * 500}

    result = _summarize(long_input)

    assert len(result) == 200
    assert result.endswith("...")
    assert result[:197] == str(long_input)[:197]


def test_estimate_tokens_counts_text_blocks():
    history = [{"role": "user", "content": [{"type": "text", "text": "a" * 400}]}]
    assert _estimate_tokens(history) == 100  # 400 chars / 4 chars-per-token


def test_estimate_tokens_counts_tool_use_name_and_input():
    history = [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "tu_1", "name": "shell_exec", "input": {"command": "ls"}}],
        }
    ]
    expected_chars = len("shell_exec") + len(str({"command": "ls"}))
    assert _estimate_tokens(history) == expected_chars // 4


def test_estimate_tokens_counts_tool_result_content():
    history = [
        {"role": "tool", "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "b" * 40, "is_error": False}]}
    ]
    assert _estimate_tokens(history) == 10


def test_estimate_tokens_sums_across_multiple_messages_and_blocks():
    history = [
        {"role": "user", "content": [{"type": "text", "text": "a" * 40}]},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "b" * 40},
                {"type": "tool_use", "id": "tu_1", "name": "grep", "input": {}},
            ],
        },
    ]
    expected = (40 + 40 + len("grep") + len(str({}))) // 4
    assert _estimate_tokens(history) == expected


def test_estimate_tokens_empty_history_is_zero():
    assert _estimate_tokens([]) == 0
