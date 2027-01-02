"""Two-Brain Debate (V3 item 8): rounds, retry/failure, saving, card, /debate."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.debate import (
    DebateRoute, DebateSettings, debate_settings, render_debate_html,
    render_debate_text, run_debate, set_debate_route, unset_message,
)

FOR = DebateRoute("prov-a", "model-for")
AGAINST = DebateRoute("prov-b", "model-against")
JUDGE = DebateRoute("prov-c", "model-judge")


def _settings(**kw):
    return DebateSettings(for_route=FOR, against_route=AGAINST,
                          judge_route=JUDGE, rounds=2, timeout=5, **kw)


def _config_home(tmp_path):
    (tmp_path / "config.yaml").write_text("debate: {}\n")
    return tmp_path


def test_config_round_trip_and_unset(tmp_path):
    home = _config_home(tmp_path)
    settings = debate_settings(home)
    assert not settings.ready
    assert settings.missing_sides() == ["for", "against"]
    assert "Modify For" in unset_message(settings)

    set_debate_route(home, "for", "Prov-A", "model-for")
    settings = debate_settings(home)
    assert settings.for_route == FOR
    assert settings.missing_sides() == ["against"]

    set_debate_route(home, "against", "prov-b", "model-against")
    settings = debate_settings(home)
    assert settings.ready
    assert settings.rounds == 3  # default exchanges


@pytest.mark.asyncio
async def test_rounds_alternate_pinned_and_isolated(tmp_path):
    calls = []

    async def fake_call(provider, model, messages, timeout):
        calls.append((provider, model, messages))
        return f"speech by {model} #{len(calls)}"

    updates = []

    async def on_update(state):
        updates.append((state.status, len(state.speeches)))

    state = await run_debate("Adopt the new engine", _settings(),
                             home=tmp_path, call=fake_call, on_update=on_update)
    assert state.status == "complete"
    assert [(c[0], c[1]) for c in calls] == [
        ("prov-a", "model-for"), ("prov-b", "model-against"),
        ("prov-a", "model-for"), ("prov-b", "model-against"),
        ("prov-c", "model-judge"),
    ]
    # Only side instruction + topic + previous rounds reach a fighter.
    for _provider, _model, messages in calls:
        assert [m["role"] for m in messages] == ["system", "user"]
        joined = "\n".join(m["content"] for m in messages)
        assert "Adopt the new engine" in joined
        assert "memory" not in joined.lower() or "no memory" in joined.lower()
    assert "speech by model-for #1" in calls[1][2][1]["content"]  # previous round
    assert "Argue for the topic" in calls[0][2][0]["content"]
    assert "Argue against the topic" in calls[1][2][0]["content"]
    assert state.verdict == "speech by model-judge #5"
    saved = Path(state.saved_path)
    assert saved.is_file() and saved.parent == tmp_path / "debates"
    text = saved.read_text()
    assert "## Verdict" in text and "Round 2 — Against" in text
    assert updates[0] == ("running", 0)
    assert updates[-1] == ("complete", 4)

    html = render_debate_html(state)
    assert "Complete" in html and "<details>" in html
    assert "Round 1 — For (model-for)" in html
    assert state.saved_path in html
    assert "current settings" not in html.lower()
    assert "[Complete]" in render_debate_text(state)


@pytest.mark.asyncio
async def test_timeout_one_retry_then_side_failed_ends_with_what_exists(tmp_path):
    attempts = {"model-for": 0, "model-against": 0, "model-judge": 0}

    async def fake_call(provider, model, messages, timeout):
        attempts[model] += 1
        if model == "model-against":
            await asyncio.Event().wait()  # per-speech timeout cuts this
        return f"ok {model}"

    settings = DebateSettings(for_route=FOR, against_route=AGAINST,
                              judge_route=JUDGE, rounds=3, timeout=0.05)
    state = await run_debate("Topic", settings, home=tmp_path, call=fake_call)
    assert attempts == {"model-for": 1, "model-against": 2, "model-judge": 1}
    assert state.status == "complete"  # judge rules on what exists
    assert state.speeches[-1].failed and state.speeches[-1].side == "against"
    assert "ended with what exists" in state.note
    assert state.verdict == "ok model-judge"
    assert Path(state.saved_path).is_file()


@pytest.mark.asyncio
async def test_first_side_failure_no_verdict_and_unset_raises(tmp_path):
    async def failing(provider, model, messages, timeout):
        raise RuntimeError("provider down")

    state = await run_debate("Topic", _settings(), home=tmp_path, call=failing)
    assert state.status == "failed"
    assert state.verdict == ""
    assert len(state.speeches) == 1 and state.speeches[0].failed

    with pytest.raises(ValueError, match="Modify For"):
        await run_debate("Topic", DebateSettings(), home=tmp_path, call=failing)


@pytest.mark.asyncio
async def test_aux_caller_pins_route_and_sends_no_tools(monkeypatch):
    """The real caller: pinned provider+model, messages only, route checked."""
    import agent.auxiliary_client as aux
    from gateway.debate import DebateRouteError, _aux_call

    seen = {}

    async def fake_async_call_llm(**kwargs):
        seen.update(kwargs)
        kwargs["route_info"].update({"provider": "prov-a", "model": "model-for"})
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="  argument  "))])

    monkeypatch.setattr(aux, "async_call_llm", fake_async_call_llm)
    text = await _aux_call("prov-a", "model-for",
                           [{"role": "user", "content": "Topic: x"}], 30)
    assert text == "argument"
    assert seen["task"] == "debate"
    assert seen["provider"] == "prov-a" and seen["model"] == "model-for"
    assert "tools" not in seen  # fighters never get tools

    async def rescued_elsewhere(**kwargs):
        kwargs["route_info"].update({"provider": "other", "model": "main-model"})
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content="rescued"))])

    monkeypatch.setattr(aux, "async_call_llm", rescued_elsewhere)
    with pytest.raises(DebateRouteError):
        await _aux_call("prov-a", "model-for",
                        [{"role": "user", "content": "Topic: x"}], 30)


class _FakeRunner:
    """Slash-handler host with card capture (digest-test shape)."""

    from gateway.slash_commands_debate import GatewayDebateCommandsMixin
    _handle_debate_command = GatewayDebateCommandsMixin._handle_debate_command
    _send_debate_final = GatewayDebateCommandsMixin._send_debate_final

    def __init__(self, home):
        self.home = home
        self.cards = []
        self.edits = []

    def _resolve_profile_home_for_source(self, source):
        return self.home

    async def _send_telegram_command_card(self, event, *, title, html=None, text=None):
        self.cards.append((title, html, text))
        return True

    async def _send_telegram_command_card_with_id(self, event, *, title, html=None, text=None):
        self.cards.append((title, html, text))
        return True, "42"

    async def _edit_telegram_command_card(self, event, *, message_id, title,
                                          text="", html=None):
        self.edits.append((message_id, html))
        return True


def _event(args):
    return SimpleNamespace(
        source=SimpleNamespace(chat_id="123", user_id="123"),
        get_command_args=lambda: args)


@pytest.mark.asyncio
async def test_slash_debate_unset_points_to_screen(tmp_path):
    runner = _FakeRunner(_config_home(tmp_path))
    assert await runner._handle_debate_command(_event("some topic")) is None
    assert "Settings → Debate (Beta)" in runner.cards[0][2]
    assert await runner._handle_debate_command(_event("")) is None
    assert "Usage: /debate" in runner.cards[1][2]


@pytest.mark.asyncio
async def test_slash_debate_live_card_edited_per_round(tmp_path, monkeypatch):
    home = _config_home(tmp_path)
    set_debate_route(home, "for", "prov-a", "model-for")
    set_debate_route(home, "against", "prov-b", "model-against")

    import gateway.debate as debate_module

    async def fake_call(provider, model, messages, timeout):
        return f"speech {model}"

    monkeypatch.setattr(debate_module, "_aux_call", fake_call)
    # run_debate resolves its default caller from the module at call time.
    runner = _FakeRunner(home)
    assert await runner._handle_debate_command(_event("Adopt it")) is None
    for task in list(getattr(runner, "_debate_tasks", [])):
        await task
    assert runner.cards and "Running" in runner.cards[0][1]
    assert runner.edits, "live card must be edited as rounds land"
    assert "Complete" in runner.edits[-1][1]
    assert list((home / "debates").glob("*.md"))
