"""Offline tests for normal-turn selection. No messaging or provider calls."""
import ast
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from gateway.web_designer import load_gate, routing


@pytest.mark.parametrize("brief", [
    "Please build a website for a photobook.", "Redesign my homepage with a new logo.",
    "I need a responsive web app for my notes.", "Could you design a landing page?",
    "एक वेबसाइट बना दो", "मेरी वेबसाइट डिजाइन करो", "ek website bana do",
    "Build a website for my photobook, don’t use stock imagery.",
    "Design a website to teach how to draw.",
])
def test_direct_requests(brief):
    assert routing.explicit_design_intent(brief)
    assert load_gate._classify(brief)[0] == "load"


@pytest.mark.parametrize("brief", [
    "Can a website be built this way?", "Review a portfolio website for errors.",
    "Summarize this:\nBuild my website", "> Build a website", "`Build a website`",
    "Build a website scraper for photos", "Build a website? Don't build anything yet.",
    "Build a website is just an example", "Please write a CSS snippet.",
    "Design a website, but do not start yet.", "Build a mobile app.", "Design a logo for my website.", "Design a portfolio of equities.",
    "/web-design", "नहीं बनाना, केवल सुझाव दो", "What does \"Build a website\" mean?",
])
def test_non_requests(brief):
    assert not routing.explicit_design_intent(brief)


def event():
    text = "Build a landing page for my photobook"
    source = NS(platform=NS(value="telegram"), chat_type="dm", is_bot=False,
                user_id="42", chat_id="42")
    msg = {"message_id": 7, "chat": {"id": 42}, "from": {"id": 42, "is_bot": False}, "text": text}
    return NS(text=text, message_id="7", message_type=NS(value="text"), source=source,
              turn_origin=lambda: None, allow_gateway_control=True, raw_message={"message": msg})


def select(e, loader, monkeypatch):
    monkeypatch.setattr(routing, "_installed_skill", loader)
    notes = ["earlier note"]
    asyncio.run(routing.append_designer_note(notes, e, e.source, "owned-dm-42"))
    assert notes[0] == "earlier note"
    return notes[1:]


def test_ephemeral_selection_preserves_user_text_and_no_existing_note_lost(monkeypatch):
    e = event()
    loader = Mock(return_value="Photobook fixture skill")
    initial = vars(e).copy()
    notes = select(e, loader, monkeypatch)
    assert len(notes) == 1 and "Photobook fixture skill" in notes[0]
    assert vars(e) == initial
    loader.assert_called_once_with("telegram", "owned-dm-42")


@pytest.mark.parametrize("change", [
    lambda e: setattr(e, "internal", True), lambda e: setattr(e, "turn_origin", lambda: "automation"),
    lambda e: setattr(e, "_rewritten_from", object()), lambda e: setattr(e, "inherit_channel_pin", True),
    lambda e: setattr(e, "raw_message", None), lambda e: setattr(e, "allow_gateway_control", False),
    lambda e: setattr(e.source, "platform", NS(value="slack")), lambda e: setattr(e.source, "chat_type", "group"),
    lambda e: setattr(e, "media_urls", ["unopened"]), lambda e: setattr(e, "message_id", "8"),
    lambda e: setattr(e.source, "user_id", "nobody"), lambda e: setattr(e.source, "chat_id", "different"),
    lambda e: e.raw_message["message"].update(forward_origin={"who":"third-party"}),
    lambda e: e.raw_message["message"]["from"].update(is_bot=True),
    lambda e: setattr(e, "text", "Build a different website."),
    lambda e: setattr(e, "edit_revision", "2"), lambda e: setattr(e, "_hermes_startup_restore_replay", True),
])
def test_unverified_events_never_discover_skills(change, monkeypatch):
    e = event()
    change(e)
    loader = Mock(side_effect=AssertionError("should not load"))
    assert not select(e, loader, monkeypatch)
    loader.assert_not_called()


@pytest.mark.parametrize("result", [None, "", RuntimeError("unavailable")])
def test_unavailable_skill_does_not_break_normal_chat(result, monkeypatch):
    loader = Mock(side_effect=result) if isinstance(result, Exception) else Mock(return_value=result)
    assert not select(event(), loader, monkeypatch)


@pytest.mark.parametrize("enabled,kind,success", [(False,"web-design",True),(True,"other",True),(True,"web-design",False),(True,"web-design",True)])
def test_installed_skill_respects_platform_registry_and_identity(monkeypatch, tmp_path, enabled, kind, success):
    monkeypatch.setitem(sys.modules, "hermes_constants", NS(get_skills_dir=lambda: tmp_path))
    payload = Mock(return_value=({"content":"actual installed content"}, None, kind) if success else None)
    monkeypatch.setitem(sys.modules, "agent.skill_commands", NS(
        get_skill_commands=lambda: {"/web-design": {"name":"web-design","skill_dir":"installed", "skill_md_path":str(tmp_path/"web-design"/"SKILL.md")}},
        _load_skill_payload=payload))
    monkeypatch.setitem(sys.modules, "agent.skill_utils", NS(get_disabled_skill_names=lambda platform: set() if enabled else {"web-design"}))
    text = routing._installed_skill("telegram", "fixture")
    assert bool(text) == (enabled and kind=="web-design" and success)
    if not enabled:
        payload.assert_not_called()


def test_non_admitted_cannot_start_even_with_genuine_intent(tmp_path):
    home = tmp_path / "designer-home"
    assert load_gate.decide_load("एक वेबसाइट बना दो", admitted=False, home=str(home),
                                 thread_id="one", chat_id="one", user_id="fixture")["reason"] == "not_admitted"
    assert not home.exists()


def test_real_preparation_stages_note_after_message_acceptance_before_sidecar_commit():
    path = Path(__file__).resolve().parents[2]/"gateway/run_turn_prepare.py"
    src = path.read_text()
    tree = ast.parse(src)
    target = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name=="_hmwa_prepare_turn")
    calls = [(getattr(n.func,"attr",getattr(n.func,"id",None)), n.lineno) for n in ast.walk(target) if isinstance(n,ast.Call)]
    def line(name):
        return max(l for k,l in calls if k==name)
    assert line("_hmwa_apply_message_timestamp") < line("append_designer_note") < line("_set_pending_turn_sidecar_notes")

def test_project_skill_with_same_name_is_never_auto_injected(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "hermes_constants", NS(get_skills_dir=lambda: tmp_path/"profile"))
    loader = Mock()
    monkeypatch.setitem(sys.modules, "agent.skill_commands", NS(
        get_skill_commands=lambda:{"/web-design":{"name":"web-design","skill_md_path":str(tmp_path/"project"/"web-design"/"SKILL.md")}},
        _load_skill_payload=loader))
    monkeypatch.setitem(sys.modules,"agent.skill_utils",NS(get_disabled_skill_names=lambda platform:set()))
    assert routing._installed_skill("telegram", "fixture") is None
    loader.assert_not_called()
