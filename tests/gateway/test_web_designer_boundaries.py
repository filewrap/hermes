"""Boundary behaviour contracts (audit 5.1-5.10, 5.16, 5.29): usage
accrues cost at a stated estimate, budgets warn then breach, fix-loop
caps stop the loop, the sandbox confines writes and sizes, approval
gates always deny, and only allowlisted licences enter the asset log.
"""
import json
from datetime import UTC, datetime, timedelta

import pytest

from gateway.web_designer import boundaries, store
from gateway.web_designer.boundaries import BoundaryViolation
from gateway.web_designer.types import Budgets


def _running_record(tmp_path):
    record = store.create_run(home=str(tmp_path / "home"), thread_id="t1",
                              user_id="u1", chat_id="c1")
    store.start_run(record)
    return record


def test_usage_accrues_tokens_and_cost_at_the_stated_rate(tmp_path):
    record = _running_record(tmp_path)
    boundaries.record_usage(record, input_tokens=1000, output_tokens=500)
    assert (record.input_tokens, record.output_tokens) == (1000, 500)
    assert record.cost_usd == pytest.approx(0.015)
    with pytest.raises(ValueError):
        boundaries.record_usage(record, input_tokens=10, output_tokens=0,
                                rate_usd_per_1k=0)


def test_default_policy_accepts_usage_above_all_removed_ceilings(tmp_path):
    record = _running_record(tmp_path)
    record.started_at = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    record.stage_data["revision_started_at"] = record.started_at
    record.iterations = 40
    record.revision_rounds = 3
    for _ in range(5):
        boundaries.record_usage(record, input_tokens=60_000, output_tokens=0, tool_calls=10,
                                rate_usd_per_1k=0.20, tool="read_file", tool_args={"name": "index"})
        boundaries.check_same_error(record, "same error")
        boundaries.check_no_progress(record, changed=False)
    assert boundaries.check_budgets(record) == []
    assert record.total_tokens == 300_000 and record.tool_calls == 50
    assert record.cost_usd == pytest.approx(60.0)
    assert boundaries.read_daily_cost(record.home) == pytest.approx(60.0)
    assert record.stage_data["same_tool_streak"]["count"] == 5
    assert record.stage_data["same_error_streak"] == 5
    assert record.stage_data["no_progress_streak"] == 5
    record.fix_attempts["R072@home"] = 4
    assert boundaries.check_fix_loop_cap(record, "R072@home") == 4


def test_optional_budget_checks_only_apply_when_supplied(tmp_path):
    record = _running_record(tmp_path)
    boundaries.record_usage(record, input_tokens=120_000, output_tokens=0, tool_calls=30)
    warnings = boundaries.check_budgets(record, budgets=Budgets(token_budget=150_000))
    assert warnings and "80%" in warnings[0]
    with pytest.raises(BoundaryViolation, match="tool-call"):
        boundaries.check_budgets(record, budgets=Budgets(tool_call_cap=30))
    boundaries.record_usage(record, input_tokens=30_000, output_tokens=0)
    with pytest.raises(BoundaryViolation, match="token budget"):
        boundaries.check_budgets(record, budgets=Budgets(token_budget=150_000))
    record.revision_rounds = 3
    with pytest.raises(BoundaryViolation, match="revision cap"):
        boundaries.check_budgets(record, budgets=Budgets(revision_cap=2))


def test_sandbox_keeps_path_confinement_but_has_no_default_file_limit(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    big = project / "big.bin"
    with big.open("wb") as f:
        f.truncate(55 * 1024**2)
    for i in range(201):
        (project / f"f{i}.txt").write_text("x", encoding="utf-8")
    assert boundaries.check_sandbox(project)["files"] == 202
    with pytest.raises(BoundaryViolation, match="escapes"):
        boundaries.check_path_within(project, tmp_path / "outside.txt")
    with pytest.raises(BoundaryViolation, match="over 2 MB"):
        boundaries.check_sandbox(project, budgets=Budgets(max_file_mb=2))
    with pytest.raises(BoundaryViolation, match="file count"):
        boundaries.check_sandbox(project, budgets=Budgets(max_files=200))
    with pytest.raises(BoundaryViolation, match="project over"):
        boundaries.check_sandbox(project, budgets=Budgets(max_total_mb=50))


def test_never_without_approval_gates_always_deny(tmp_path):
    for action in ("publish", "deploy", "spend", "pii", "contact",
                   "dns", "delete", "destructive"):
        result = boundaries.require_approval(action, detail="example.com")
        assert result["approved"] is False
        assert "approval" in result["reason"]
        assert "example.com" in result["reason"]


def test_daily_cost_cap_accumulates_across_runs(tmp_path):
    """Audit 5.8: $10/day across every run under one home. Six $1.80
    builds stay under the $2 per-build cap individually but total
    $10.80 for the day, so the sixth run breaches; five ($9.00) pass."""
    home = tmp_path / "home"
    for i in range(5):
        record = store.create_run(home=str(home), thread_id=f"t{i}",
                                  user_id="u1", chat_id="c1")
        store.start_run(record)
        boundaries.record_usage(record, input_tokens=1800, output_tokens=0,
                                rate_usd_per_1k=1.0)
        assert boundaries.check_budgets(record) == []
    assert boundaries.read_daily_cost(str(home)) == pytest.approx(9.0)
    sixth = store.create_run(home=str(home), thread_id="t5",
                             user_id="u1", chat_id="c1")
    store.start_run(sixth)
    boundaries.record_usage(sixth, input_tokens=1800, output_tokens=0,
                            rate_usd_per_1k=1.0)
    with pytest.raises(BoundaryViolation, match="daily cost"):
        boundaries.check_budgets(sixth, budgets=Budgets(daily_cost_budget_usd=10))


def test_daily_cost_cap_ignores_yesterday(tmp_path):
    """The daily ledger is per calendar day (Asia/Kolkata): yesterday's
    spend never counts against today."""
    from zoneinfo import ZoneInfo

    home = tmp_path / "home"
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    yesterday = today - timedelta(days=1)
    ledger_dir = home / "web-designer" / "daily_cost"
    ledger_dir.mkdir(parents=True)
    (ledger_dir / f"{yesterday.isoformat()}.json").write_text(
        json.dumps({"date": yesterday.isoformat(), "total_cost_usd": 9.99}),
        encoding="utf-8")
    record = _running_record(tmp_path)
    boundaries.record_usage(record, input_tokens=500, output_tokens=0,
                            rate_usd_per_1k=1.0)
    assert boundaries.read_daily_cost(str(home)) == pytest.approx(0.5)
    assert boundaries.check_budgets(record) == []


def test_license_allowlist_and_asset_provenance_log(tmp_path):
    assert boundaries.check_license("https://unsplash.com/photos/x",
                                    "Unsplash License") is True
    assert boundaries.check_license("https://fonts.google.com/specimen/Inter",
                                    "SIL OFL") is True
    assert boundaries.check_license("https://lucide.dev/icons/x", "ISC") is True
    assert boundaries.check_license("https://example.com/img.png",
                                    "CC BY 4.0") is False
    assert boundaries.check_license("https://example.com/img.png",
                                    "personal use only") is False
    assert boundaries.check_license("https://example.com/img.png",
                                    "unknown licence") is False
    assert boundaries.check_license("https://flaticon.com/icon/x", "MIT") is False
    record = _running_record(tmp_path)
    entry = boundaries.record_asset(record, "https://unsplash.com/photos/x",
                                    "Unsplash License")
    assert entry["source_url"] == "https://unsplash.com/photos/x"
    assets = json.loads(
        (tmp_path / "home" / "web-designer" / record.run_id
         / "assets.json").read_text(encoding="utf-8"))
    assert assets["assets"][0]["license"] == "Unsplash License"
    with pytest.raises(BoundaryViolation, match="licence blocked"):
        boundaries.record_asset(record, "https://example.com/img.png",
                                "unknown licence")
