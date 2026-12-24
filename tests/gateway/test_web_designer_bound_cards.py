"""Offline state/card integration. Only native keyboard and message I/O are faked."""
import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.web_designer import checkpoints, store


@pytest.fixture
def cards(monkeypatch):
    pkg = "_designer_test_transport"
    package = ModuleType(pkg)
    package.__path__ = []
    monkeypatch.setitem(sys.modules, pkg, package)
    for suffix, attrs in (
        ("mtproto_rich", {"inline_markup": lambda rows: rows, "rich_button": lambda *a, **k: "link"}),
        ("rich_ui", {"_settings_badge": lambda *a: "status"}),
        ("callback_answer", {"answer_callback": AsyncMock()}),
    ):
        module = ModuleType(pkg + "." + suffix)
        vars(module).update(attrs)
        monkeypatch.setitem(sys.modules, module.__name__, module)
    path = Path(__file__).resolve().parents[2] / "plugins/platforms/telegram/web_designer_ui.py"
    spec = importlib.util.spec_from_file_location(pkg + ".web_designer_ui", path)
    ui = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ui)
    ui._edit_card = AsyncMock()
    return ui


@pytest.mark.parametrize("gate", ["brief", "wireframe", "direction", "preview"])
def test_generated_owner_control_rejects_stale_or_other_chat_then_decides(cards, tmp_path, gate):
    record = store.create_run(home=tmp_path, thread_id="t", user_id="u", chat_id="c")
    store.start_run(record)
    payload = {"directions": ["One", "Two"]} if gate == "direction" else {"content": "first"}
    checkpoints.request_checkpoint(record, gate, payload=payload)
    adapter = SimpleNamespace(gateway_runner=SimpleNamespace(_resolve_profile_home_for_source=lambda s: tmp_path),
                              _source_session_key=lambda s: getattr(s, "key", ""))
    source = SimpleNamespace(user_id="u", chat_id="c", key="t")
    def tap(src, data):
        return asyncio.run(cards.handle_web_designer_callback(adapter, object(), src, data))
    def first_button(r):
        _, rows = cards.progress_card(r)
        data = rows[0][0][1]
        assert len(data.encode()) <= 64
        return data
    old = first_button(record)
    checkpoint_id = record.stage_data["pending_checkpoint"]["checkpoint_id"]
    checkpoints.record_decision(record, gate, "reject", checkpoint_id=checkpoint_id)
    checkpoints.request_checkpoint(record, gate, payload=payload)
    new = first_button(record)
    assert old != new
    assert tap(source, old)
    assert tap(SimpleNamespace(user_id="u", chat_id="other", key="t"), new)
    assert tap(SimpleNamespace(user_id="other", chat_id="c", key="t"), new)
    assert tap(SimpleNamespace(user_id="u", chat_id="c", key="wrong-topic"), new)
    assert tap(SimpleNamespace(user_id="u", chat_id="c"), new)
    session_key = adapter._source_session_key
    del adapter._source_session_key
    assert tap(source, new)
    adapter._source_session_key = session_key
    assert store.load_run(tmp_path, record.run_id).status == "awaiting_checkpoint"
    assert tap(source, new)
    assert tap(source, new)
    saved = store.load_run(tmp_path, record.run_id)
    assert saved.status == "running"
    assert [e["decision"] for e in saved.checkpoint_decisions] == ["reject", "approve"]
    assert saved.checkpoint_decisions[1]["checkpoint_id"] == new.split(":")[-1]
    assert cards._edit_card.await_count == 1
    if gate == "direction":
        assert saved.stage_data["direction"]["chosen"] == "One"


def test_live_preview_card_is_not_labeled_visual_review(cards, tmp_path):
    record = store.create_run(home=tmp_path, thread_id="t", user_id="u", chat_id="c")
    store.start_run(record)
    checkpoints.request_checkpoint(record, "preview", payload={"mode": "live", "journey": "open drawer"})
    record.stage_data["pending_checkpoint"]["evidence_id"] = "a" * 64
    html, markup = cards.progress_card(record)
    assert "does not show the rendered design" in html
    assert "Inspect the build separately" in html
    assert markup[0][0][0] == "Approve functional checks"
