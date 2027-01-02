"""V3 item 12: offline Drain-style log summarizer."""
from datetime import datetime, timedelta

from agent.log_summarizer import (
    join_records, mask_text, render_summary, summarize_log_files,
    summarize_lines, summarize_records, summarize_text,
)


def _line(ts, level, logger, msg):
    return f"2026-12-25 {ts} {level} [{ 'sess_x'}] {logger}: {msg}"


def test_traceback_joins_header_and_exception_names_group():
    lines = []
    for i in range(3):
        lines += [
            _line(f"09:0{i}:00", "ERROR", "gateway.run", "Turn failed"),
            "Traceback (most recent call last):",
            f'  File "/home/user/hermes/gateway/run.py", line {100+i}, in handle',
            "    raise ValueError('x')",
            f"ValueError: bad input {i}",
        ]
    summary = summarize_lines(lines)
    assert summary.total_records == 3
    assert len(summary.groups) == 1
    group = summary.groups[0]
    assert group.count == 3
    assert "ValueError" in group.template
    assert "File" not in group.template
    assert group.first_seen.hour == 9 and group.last_seen.minute == 2


def test_masking_clusters_ids_paths_numbers():
    lines = [
        _line("10:00:00", "WARNING", "a.b", "Request 12345 to /srv/app/data/file.db timed out after 30s"),
        _line("10:01:00", "WARNING", "a.b", "Request 98765 to /srv/app/other/file.db timed out after 45s"),
        _line("10:02:00", "WARNING", "a.b", "Message not modified"),
    ]
    summary = summarize_lines(lines)
    assert summary.groups[0].count == 2
    assert "<*>" in summary.groups[0].template
    assert "12345" not in summary.groups[0].template


def test_min_level_and_since_filter():
    lines = [
        _line("08:00:00", "INFO", "a.b", "started"),
        _line("09:00:00", "ERROR", "a.b", "broke"),
        _line("10:00:00", "ERROR", "a.b", "broke"),
    ]
    summary = summarize_lines(lines, min_level="WARNING",
                              since=datetime(2026, 12, 25, 9, 30))
    assert summary.total_records == 1
    assert summary.groups[0].count == 1


def test_generic_text_api_for_chat_history():
    summary = summarize_records(["deploy finished ok"] * 4 + ["deploy failed"] * 2)
    assert summary.groups[0].count == 4
    assert "4×" in render_summary(summary)


def test_summarize_log_files_missing_and_present(tmp_path):
    assert summarize_log_files(tmp_path).total_records == 0
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "errors.log").write_text(
        _line("11:00:00", "ERROR", "x.y", "boom 1") + "\n"
        + _line("11:01:00", "ERROR", "x.y", "boom 2") + "\n")
    (logs / "gateway.log").write_text(
        _line("11:02:00", "INFO", "x.y", "hello") + "\n")
    summary = summarize_log_files(tmp_path)
    assert summary.total_records == 2
    assert summary.groups[0].count == 2


def test_mask_text_uuid_and_url():
    masked = mask_text("id 123e4567-e89b-12d3-a456-426614174000 see https://example.com/a?b=1")
    assert "123e4567" not in masked and "example.com" not in masked


def test_join_records_leading_continuation_kept():
    records = join_records(["orphan detail", _line("12:00:00", "ERROR", "a.b", "real")])
    assert len(records) == 2
