"""Regression tests crossing the public preview record and judging seam."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from gateway.web_designer import machine, store
from gateway.web_designer.types import STAGE_KEYS
from tools import web_designer_tool as api


@pytest.fixture
def run(tmp_path):
    r = store.create_run(home=tmp_path, thread_id="test", user_id="owner", chat_id="test")
    store.start_run(r)
    project = Path(r.project_dir)
    (project / "index.html").write_text(
        "<!doctype html><html lang='en'><title>Objects</title>"
        "<main><h1>Objects</h1></main></html>"
    )
    shots = project / "shots"
    shots.mkdir()
    r.completed_stages = list(STAGE_KEYS[:STAGE_KEYS.index("preview")])
    r.stage = "preview"
    return r


def _legacy_record(r, shots):
    # These are pre-upgrade records (including incomplete/bad paths): test
    # their read-only judge compatibility, not authority to advance a new run.
    r.stage_data["preview"] = {"url_or_path": "http://localhost:8080",
                              "screenshots": shots, "console_log": []}
    store.save_run(r)


def _judge(r, kind):
    with patch.object(api, "_home", return_value=r.home):
        return json.loads(api.web_designer_judge(r.run_id, kind))


def _capture(r, width):
    pil = pytest.importorskip("PIL.Image")
    path = Path(r.project_dir) / "shots" / f"{width}.png"
    pil.new("RGB", (width, 32), "white").save(path)
    return path


def test_http_preview_paths_go_through_normal_judges(run):
    files = [_capture(run, w) for w in (1440, 768, 375)]
    _legacy_record(run, {375: "shots/375.png", "1440": str(files[0]), 768: str(files[1])})
    saved = store.load_run(run.home, run.run_id)
    assert api._judge_inputs(saved)["screenshots"] == [str(f) for f in files]
    for kind in ("visual", "responsive"):
        verdict = _judge(run, kind)
        assert verdict["judger"] == kind and not verdict["unjudged"]
        assert not any("screenshot evidence unreadable" in f["actual"]
                       for f in verdict["findings"])
        assert "screenshot_evidence" not in verdict["measured"]
    assert "R096" not in _judge(run, "responsive")["unchecked"]


def test_explicit_unavailable_keeps_mapped_sweep_unchecked(run):
    p1 = _capture(run, 1440)
    p2 = _capture(run, 768)
    _legacy_record(run, {"1440": str(p1), "768": str(p2), "375": {"unavailable": "no browser"}})
    assert api._judge_inputs(run)["screenshots"] is None
    for kind in ("visual", "responsive"):
        v = _judge(run, kind)
        assert v["measured"]["screenshot_evidence"] == "unavailable"
        assert not v["unjudged"]  # the source-only rules still ran
    assert "R096" in _judge(run, "responsive")["unchecked"]


def test_missing_file_reports_path_not_viewport(run):
    _legacy_record(run, {k: f"shots/{k}.png" for k in ("1440", "768", "375")})
    assert any("shots/375.png" in f["evidence"] for f in _judge(run, "responsive")["findings"])


def test_legacy_paths_and_delivery_gate_stay_compatible(run):
    files = [str(_capture(run, w)) for w in (1440, 768, 375)]
    run.stage_data["preview"] = {"screenshots": files}
    assert api._judge_inputs(run)["screenshots"] == files
    run.completed_stages = list(STAGE_KEYS[:STAGE_KEYS.index("delivery")])
    with pytest.raises(ValueError, match="No current human approval"):
        machine.advance(run, "delivery", data={"package": {"manifest": "site"}, "verdict_summary": "present"})
    assert "delivery" not in run.completed_stages


def test_map_paths_outside_run_are_not_passed_to_judges(run, tmp_path):
    p1 = _capture(run, 1440)
    p2 = _capture(run, 768)
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"unrelated run data")
    _legacy_record(run, {"1440": str(p1), "768": str(p2), "375": str(outside)})
    assert api._judge_inputs(run)["screenshots"] is None
    v = _judge(run, "visual")
    assert v["measured"]["screenshot_evidence"] == "unavailable"
