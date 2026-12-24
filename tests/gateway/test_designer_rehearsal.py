"""HTTP preview, normal agent entry, isolated browser errors, and actual render gate."""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen
from unittest.mock import patch

import pytest
from gateway.web_designer import rehearsal as re
from gateway.web_designer import store
from tools import web_designer_tool as api

STEPS = [{"action":"scroll_to","test_id":"detail"},
         {"action":"click","test_id":"detail"},
         {"action":"expect_visible","test_id":"pane"}]
PAGE = """<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Notebook</title><link rel="stylesheet" href="theme.css"><h1>Workshop notebook</h1>
<article>Opening</article><button data-testid="detail" onclick="document.querySelector('aside').hidden=false">View</button>
<aside data-testid="pane" hidden>Paper detail</aside>"""
STYLE = "article{height:130vh} @media(max-width:400px){main,article{min-width:901px}}"

@pytest.fixture
def owned(tmp_path):
    record = store.create_run(home=tmp_path, thread_id="thread", user_id="owner", chat_id="room")
    store.start_run(record)
    project = Path(record.project_dir)
    (project/"index.html").write_text(PAGE)
    (project/"theme.css").write_text(STYLE)
    record.completed_stages = ["build"]
    record.stage = "preview"
    record.stage_data["build"] = {"preview_assets":["index.html","theme.css"], "preview_entry":"index.html"}
    store.save_run(record)
    return record, SimpleNamespace(gateway_session_key="thread",user_id="owner",chat_id="room")


def invoke(owned, steps=STEPS):
    r, owner=owned
    with patch.object(api, "_home", return_value=r.home):
        return json.loads(api._handler("web_designer_rehearse")(
            {"run_id":r.run_id,"journey":"open paper","steps":steps},parent_agent=owner))


def test_run_owned_http_snapshot_and_fix_bind_different_digest(owned):
    r, _ = owned
    old, entry, a=re.public_build(r)
    with re.preview_server(old) as base:
        with urlopen(base+entry) as page:
            assert page.read().decode() == PAGE and page.headers["Cache-Control"] == "no-store"
        assert urlopen(base+"theme.css").read().decode()==STYLE
        with pytest.raises(Exception): urlopen(base+"unlisted.js")
        (Path(r.project_dir)/"theme.css").write_text("article{height:130vh;max-width:100%}")
        # Only the captured version is served until the next rehearsal.
        assert urlopen(base+"theme.css").read().decode()==STYLE
    assert re.public_build(r)[2]!=a


def test_no_provider_or_vision_claim_when_browser_is_missing(owned, monkeypatch):
    # Exercise the missing SDK path even on machines with Playwright installed.
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    answer = invoke(owned)
    assert "ModuleNotFoundError" in answer["reason"]
    assert answer["status"]=="unavailable" and answer["viewports"]==[]
    assert answer["visual_critique"]=="unchecked"
    assert store.read_audit(owned[0])[-1]["event"]=="designer_rehearsal"
    assert answer["build_id"]==re.public_build(owned[0])[2]


def test_tool_needs_matching_conversation_and_completed_owned_build(owned):
    r, owner=owned
    owner.chat_id="different"
    assert "error" in invoke(owned)
    owner.chat_id=r.chat_id
    r.completed_stages=[]
    store.save_run(r)
    assert "error" in invoke(owned)


def test_no_model_script_or_remote_target_and_no_pass_without_assertion():
    for steps in [[{"action":"evaluate","code":"anything"}],
                  [{"action":"goto","url":"somewhere"}], [{"action":"tab"}]]:
        with pytest.raises(ValueError):
            re.validate_journey(steps)


def test_missing_public_manifest_stays_unavailable(owned):
    r,_=owned
    r.stage_data["build"]={"files":["index.html","theme.css"]}
    store.save_run(r)
    result=invoke(owned)
    assert result["status"]=="unavailable" and "preview_assets" in result["reason"]


@pytest.fixture(scope="module")
def sandboxed_chromium():
    """Default CI need not install a browser; an explicit renderer must work."""
    explicit = bool(os.environ.get("HERMES_DESIGNER_CHROMIUM_EXECUTABLE"))
    if explicit:
        from playwright import sync_api
    else:
        sync_api = pytest.importorskip("playwright.sync_api", reason="Optional Playwright SDK is not installed")
    with sync_api.sync_playwright() as playwright:
        try:
            playwright.chromium.launch(**re.launch_options()).close()
        except sync_api.Error as exc:
            if not explicit and "Executable doesn't exist at" in str(exc):
                pytest.skip("Optional sandboxed Chromium is not installed")
            raise


def test_actual_desktop_tablet_phone_live_scroll_click_and_repair(owned, sandboxed_chromium):
    first=invoke(owned)
    assert first["status"]=="failed"
    assert len(first["viewports"])==3
    narrow=next(v for v in first["viewports"] if v["width"]==375)
    assert "horizontal overflow" in narrow["findings"]
    assert "Workshop notebook" in narrow["accessibility"]
    assert narrow["steps"][0]["scroll_y"]>0 and all(s["result"]=="passed" for s in narrow["steps"])
    assert all(v["status"]=="passed" for v in first["viewports"] if v["width"]!=375)
    (Path(owned[0].project_dir)/"theme.css").write_text("article{height:130vh;max-width:100%}")
    fixed=invoke(owned)
    assert fixed["status"]=="passed" and fixed["build_id"]!=first["build_id"]
    assert fixed["visual_critique"]=="unchecked"
    assert [x["build_id"] for x in store.read_audit(owned[0]) if x["event"]=="designer_rehearsal"]==[
        first["build_id"], fixed["build_id"]]


def call_dev(owned, phase, session=None):
    record, owner = owned
    with patch.object(api, "_home", return_value=record.home):
        return json.loads(api._handler("web_designer_rehearse")(
            {"run_id": record.run_id, "journey": "open details", "steps": STEPS,
             "phase": phase, "dev_session": session}, parent_agent=owner))


def test_dev_reload_missing_session_cannot_fake_new_navigation(owned):
    rejected = call_dev(owned, "reload_dev", "absent")
    assert rejected["status"] == "unavailable" and not rejected["viewports"]


def test_real_same_page_dev_server_reload_after_edit(owned, sandboxed_chromium):
    first = call_dev(owned, "start_dev")
    assert first["status"] == "failed", first
    session = first["dev_session"]
    try:
        assert re.current_pass_receipt(owned[0]) is None
        assert all(v["metrics"]["navigation_type"] == "navigate" for v in first["viewports"])
        assert [v["width"] for v in first["viewports"] if "horizontal overflow" in v["findings"]] == [375]
        assert call_dev(owned, "start_dev")["status"] == "unavailable"
        # Independent builder writes local approved output while SAME server/browser stay alive.
        (Path(owned[0].project_dir)/"theme.css").write_text("article{height:130vh;max-width:100%}")
        fixed = call_dev(owned, "reload_dev", session)
        assert fixed["status"] == "passed", fixed
        assert re.current_pass_receipt(owned[0], "open details")["build_id"] == fixed["build_id"]
        assert re.current_pass_receipt(owned[0], "unrelated") is None
        assert fixed["dev_session"] == session
        assert fixed["previous_build_id"] == first["build_id"] != fixed["build_id"]
        assert [v["width"] for v in fixed["viewports"]] == list(re.WIDTHS)
        assert all(v["metrics"]["navigation_type"] == "reload" for v in fixed["viewports"])
        assert all(v["metrics"]["content_width"] == v["width"] for v in fixed["viewports"])
        assert all(v["steps"][0]["scroll_y"] > 0 and "Paper detail" in v["accessibility"]
                   for v in fixed["viewports"])
    finally:
        assert call_dev(owned, "close_dev", session)["status"] == "closed"
    assert re.current_pass_receipt(owned[0])["build_id"] == fixed["build_id"]
    (Path(owned[0].project_dir)/"theme.css").write_text("article{height:130vh}")
    assert re.current_pass_receipt(owned[0]) is None
    assert call_dev(owned, "reload_dev", session)["status"] == "unavailable"
