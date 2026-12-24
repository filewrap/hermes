"""Official submit route through actual four human gates, using a local test site."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.web_designer import store
from gateway.web_designer.types import STAGE_KEYS
from tools import web_designer_tool as api
from tests.gateway.test_designer_rehearsal import sandboxed_chromium
from tests.gateway.test_web_designer_bound_cards import cards
from tests.gateway.test_web_designer_machine import _public_fixture, _valid


@pytest.fixture
def workflow(cards, tmp_path, monkeypatch):
    monkeypatch.setattr(api, "_home", lambda: str(tmp_path))
    agent = SimpleNamespace(gateway_session_key="a:telegram:dm:c", user_id="u", chat_id="c")
    start = json.loads(api.web_designer_start("Design a website for my ceramics studio", parent_agent=agent))
    assert start["status"] == "started", start
    rid = start["run_id"]
    def read(): return store.load_run(tmp_path, rid)
    _public_fixture(read())
    project = Path(read().project_dir)
    (project / "tokens.json").write_text('{"color":{"text":{"$value":"#111111"}}}')
    (project / "performance-budget.json").write_text('{"resourceSizes":[{"resourceType":"script","budget":200}]}')
    data = _valid("tokens.json"); data["colour"]["contrast_table"] = {"text/bg": 7.0}
    source = SimpleNamespace(user_id="u", chat_id="c")
    adapter = SimpleNamespace(gateway_runner=SimpleNamespace(_resolve_profile_home_for_source=lambda s: tmp_path),
                              _source_session_key=lambda s: agent.gateway_session_key, _send_rich_ui=AsyncMock())
    def submit(stage, override=None):
        d = data.get(stage) if override is None else override
        return json.loads(api.web_designer_submit(rid, stage, d, parent_agent=agent))
    def tap(gate):
        assert asyncio.run(cards.show_review(adapter, source, rid))
        _html, markup = adapter._send_rich_ui.await_args.args[1:]
        data = markup[0][0][1]
        assert asyncio.run(cards.handle_web_designer_callback(adapter, object(), source, data))
        assert read().checkpoint_decisions[-1]["gate"] == gate
    return agent, rid, read, submit, tap, project


def test_start_to_official_delivery_four_real_receipts(workflow):
    _agent, rid, read, submit, tap, _project = workflow
    for stage in STAGE_KEYS[1:]:
        result = submit(stage)
        assert "error" not in result, (stage, result)
        if stage in {"brief","wireframe","direction","preview"}:
            assert result["human_review_command"] == "/design_review " + rid
            assert submit("delivery", {})["status"] == "awaiting_checkpoint"
            tap(stage)
    saved = read()
    assert len(saved.stage_data["checkpoints"]["decisions"]) == 4
    assert len({e["evidence_id"] for e in saved.checkpoint_decisions}) == 4
    assert saved.stage_data["preview"]["mode"] == "supplied_stills"
    assert saved.stage_data["direction"]["chosen"] == "calm"
    assert saved.completed_stages == list(STAGE_KEYS) and saved.status == "done"
    delivery = saved.stage_data["delivery"]
    assert delivery["verdict_summary"]["performance"]["unchecked"]  # not field metrics
    assert delivery["package"]["manifest"]["public_entry"] == "index.html"


def test_changed_build_cannot_use_old_preview_receipt(workflow):
    _, _, read, submit, tap, project = workflow
    for stage in STAGE_KEYS[1:STAGE_KEYS.index("checkpoints")]:
        assert "error" not in submit(stage)
        if stage in {"brief","wireframe","direction","preview"}: tap(stage)
    (project / "index.html").write_text("<main>New design</main>")
    assert "changed after review" in submit("checkpoints")["error"]
    reopened = submit("preview")
    assert reopened.get("status") == "awaiting_checkpoint", reopened
    tap("preview")
    assert "checkpoints" not in read().completed_stages


def test_live_preview_stage_does_not_need_stills(workflow, sandboxed_chromium):
    agent, rid, read, submit, tap, project = workflow
    for stage in STAGE_KEYS[1:STAGE_KEYS.index("preview")]:
        assert "error" not in submit(stage)
        if stage in {"brief","wireframe","direction"}: tap(stage)
    fake = submit("preview", {"mode":"live","journey":"claim","screenshots": {}})
    assert "error" in fake
    (project / "index.html").write_text('<!doctype html><meta name="viewport" content="width=device-width"><title>Garden</title><main><h1>Garden</h1><button id="go" data-testid="go" onclick="document.querySelector(\'#result\').hidden=false">Find</button><p id="result" data-testid="result" hidden>Found</p></main>')
    receipt = json.loads(api.web_designer_rehearse(rid, "Find details",
       [{"action":"click","test_id":"go"}, {"action":"expect_visible","test_id":"result"}], parent_agent=agent))
    assert receipt.get("status") == "passed", receipt
    assert submit("preview", {})["status"] == "awaiting_checkpoint"
    tap("preview")
    preview = read().stage_data["preview"]
    assert preview["mode"] == "live" and "screenshots" not in preview
    assert set(preview["viewports"]) == {375,768,1440} and preview["visual_critique"] == "unchecked"
