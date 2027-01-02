"""Task-end line (Telegram Beta): gates, counting, verdict clause, formatting.

The line is fully off unless ``platforms.telegram.task_end_line`` is on,
never fires on plain chat, and a failed verdict call omits only the
clause — the counted facts still show.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from gateway.task_end_line import (
    collect_task_end_stats,
    format_task_end_line,
    maybe_task_end_line,
    task_end_gates_pass,
    task_end_line_enabled,
)

ON = {"platforms": {"telegram": {"task_end_line": True}}}


def _tool_call(call_id, name):
    return {"id": call_id, "function": {"name": name, "arguments": "{}"}}


def _work_result(**overrides):
    """A turn with 3 tool calls (patch + terminal + read) and 2 assistant rows."""
    messages = [
        {"role": "user", "content": "earlier"},
        {"role": "assistant", "content": "earlier reply"},
        {"role": "user", "content": "fix it"},
        {"role": "assistant", "content": "Working on it.",
         "tool_calls": [_tool_call("c1", "patch"), _tool_call("c2", "terminal")]},
        {"role": "tool", "tool_call_id": "c1",
         "content": json.dumps({"diff": "--- a/x\n+++ b/x\n+one\n+two\n-old\n"})},
        {"role": "tool", "tool_call_id": "c2", "content": "ok"},
        {"role": "assistant", "content": "", "tool_calls": [_tool_call("c3", "read_file")]},
        {"role": "tool", "tool_call_id": "c3", "content": "contents"},
        {"role": "assistant", "content": "Fixed."},
    ]
    result = {
        "messages": messages,
        "current_turn_user_idx": 2,
        "history_offset": 2,
        "_turn_input_tokens": 1000,
        "_turn_output_tokens": 234,
    }
    result.update(overrides)
    return result


_HISTORY = [{"role": "user", "content": "earlier"},
            {"role": "assistant", "content": "earlier reply"}]


def _fake_caller(text):
    def caller(**kwargs):
        assert kwargs["task"] == "task_end_line"
        assert kwargs["tools"] if "tools" in kwargs else True
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=text))])
    return caller


def test_enabled_only_on_telegram_when_beta_on():
    assert task_end_line_enabled(ON, "telegram") is True
    assert task_end_line_enabled(ON, "discord") is False
    assert task_end_line_enabled({}, "telegram") is False
    assert task_end_line_enabled(None, "telegram") is False
    assert task_end_line_enabled({"platforms": {"telegram": "junk"}}, "telegram") is False


def test_counts_steps_edits_commands_messages_turn_and_tokens():
    stats = collect_task_end_stats(_work_result(), _HISTORY, 42.0)
    assert stats.tool_calls == 3
    assert stats.assistant_messages == 3
    assert stats.counted_steps == 6
    assert stats.messages_sent == 2
    assert stats.edited_files == 1
    assert (stats.lines_added, stats.lines_removed) == (2, 1)
    assert stats.commands == 1
    assert stats.turn_number == 2
    assert stats.tokens == 1234
    line = format_task_end_line(stats, "Done: fixed the redirect")
    assert line == (
        "— Done: fixed the redirect · 42.0s · edited 1 file +2 -1 · "
        "ran 1 command · 2 messages sent · turn 2 · 1,234 tokens"
    )


def test_plain_chat_never_qualifies():
    result = {"messages": [{"role": "user", "content": "hi"},
                           {"role": "assistant", "content": "hi"}],
              "current_turn_user_idx": 0}
    stats = collect_task_end_stats(result, [], 90.0)
    assert stats.counted_steps == 1
    assert task_end_gates_pass(stats, failed=False, interrupted=False) is False


def test_toolless_turn_needs_four_steps_and_thirty_seconds():
    messages = [{"role": "user", "content": "explain"}] + [
        {"role": "assistant", "content": f"part {i}"} for i in range(4)
    ]
    result = {"messages": messages, "current_turn_user_idx": 0}
    fast = collect_task_end_stats(result, [], 12.0)
    assert task_end_gates_pass(fast, failed=False, interrupted=False) is False
    slow = collect_task_end_stats(result, [], 31.0)
    assert task_end_gates_pass(slow, failed=False, interrupted=False) is True


def test_hard_error_without_tool_work_gets_no_line():
    messages = [{"role": "user", "content": "explain"}] + [
        {"role": "assistant", "content": f"part {i}"} for i in range(4)
    ]
    result = {"messages": messages, "current_turn_user_idx": 0, "failed": True}
    stats = collect_task_end_stats(result, [], 45.0)
    assert task_end_gates_pass(stats, failed=True, interrupted=False) is False
    # Failed WITH tool work still shows (verdict says not/partly done).
    work = collect_task_end_stats(_work_result(failed=True), _HISTORY, 42.0)
    assert task_end_gates_pass(work, failed=True, interrupted=False) is True


def test_maybe_line_off_by_default_and_no_verdict_call():
    calls = []

    def caller(**kwargs):
        calls.append(kwargs)
        return _fake_caller("Done: x")(**kwargs)

    line = asyncio.run(maybe_task_end_line(
        user_config={}, platform_key="telegram", agent_result=_work_result(),
        history=_HISTORY, elapsed_seconds=42.0, request_text="fix it",
        final_response="Fixed.", caller=caller,
    ))
    assert line == ""
    assert calls == []


def test_maybe_line_with_verdict_clause():
    line = asyncio.run(maybe_task_end_line(
        user_config=ON, platform_key="telegram", agent_result=_work_result(),
        history=_HISTORY, elapsed_seconds=42.0, request_text="fix it",
        final_response="Fixed.", caller=_fake_caller("Partly done: patch applied; pending: live test"),
    ))
    assert line.startswith("— Partly done: patch applied; pending: live test · 42.0s ·")
    assert line.endswith("turn 2 · 1,234 tokens")


def test_verdict_failure_omits_clause_only():
    def caller(**kwargs):
        raise RuntimeError("provider down")

    line = asyncio.run(maybe_task_end_line(
        user_config=ON, platform_key="telegram", agent_result=_work_result(),
        history=_HISTORY, elapsed_seconds=42.0, request_text="fix it",
        final_response="Fixed.", caller=caller,
    ))
    assert line == (
        "— 42.0s · edited 1 file +2 -1 · ran 1 command · "
        "2 messages sent · turn 2 · 1,234 tokens"
    )


def test_unusable_verdict_reply_omits_clause_only():
    line = asyncio.run(maybe_task_end_line(
        user_config=ON, platform_key="telegram", agent_result=_work_result(),
        history=_HISTORY, elapsed_seconds=42.0, request_text="fix it",
        final_response="Fixed.", caller=_fake_caller("Sure! All good here."),
    ))
    assert "Done" not in line
    assert line.startswith("— 42.0s ·")


def test_tokens_omitted_when_no_turn_delta_stamped():
    result = _work_result()
    del result["_turn_input_tokens"], result["_turn_output_tokens"]
    result["total_tokens"] = 999999  # session-cumulative: must not be shown
    stats = collect_task_end_stats(result, _HISTORY, 42.0)
    assert stats.tokens is None
    assert "tokens" not in format_task_end_line(stats)


def test_transport_defaults_to_llm_and_reads_offline():
    from gateway.task_end_line import task_end_line_transport

    assert task_end_line_transport(ON) == "llm"
    assert task_end_line_transport(
        {"platforms": {"telegram": {"task_end_line": True,
                                     "task_end_line_transport": "offline"}}}
    ) == "offline"
    assert task_end_line_transport(
        {"platforms": {"telegram": {"task_end_line_transport": "junk"}}}
    ) == "llm"
    assert task_end_line_transport(None) == "llm"


def test_offline_transport_makes_no_llm_call_and_still_clauses():
    calls = []

    def caller(**kwargs):
        calls.append(kwargs)
        raise AssertionError("offline transport must not call the LLM")

    config = {"platforms": {"telegram": {"task_end_line": True,
                                          "task_end_line_transport": "offline"}}}
    line = asyncio.run(maybe_task_end_line(
        user_config=config, platform_key="telegram", agent_result=_work_result(),
        history=_HISTORY, elapsed_seconds=42.0, request_text="fix it",
        final_response="Fixed the redirect.\nFixed the redirect.",
        caller=caller,
    ))
    assert calls == []
    assert line.startswith("— Done:")
    assert "42.0s" in line


def test_offline_clause_failed_turn_says_not_done():
    from gateway.task_end_line import offline_verdict_clause

    stats = collect_task_end_stats(_work_result(failed=True), _HISTORY, 42.0)
    clause = offline_verdict_clause(
        final_response="Provider returned 503.", stats=stats,
        failed=True, interrupted=False)
    assert clause.startswith("Not done:")
