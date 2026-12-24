"""Gateway model-switch confirmation: one always-visible blockquote line.

The notice shows the model actually in effect after the switch, with
provider/window/price/capabilities from that exact model's catalog entry.
A resolver fallback window is a guess and never reaches the line.
"""

from types import SimpleNamespace

import pytest

from agent.models_dev import ModelInfo
from gateway.config import Platform
from gateway.run import GatewayRunner
from gateway.session import SessionSource
from gateway.slash_commands_model import _ModelSwitchContext
from hermes_cli.model_switch import ModelSwitchResult


def _runner():
    runner = object.__new__(GatewayRunner)
    runner.adapters = {}
    runner._session_model_overrides = {}
    runner._running_agents = {}
    runner.config = SimpleNamespace(multiplex_profiles=False)
    return runner


def _ctx(tmp_path):
    return _ModelSwitchContext(
        session_key="s",
        source=SessionSource(platform=Platform.TELEGRAM, chat_id="1", chat_type="dm"),
        config_path=tmp_path / "config.yaml", persist_global=False,
        current_model="claude-haiku-4-5", current_provider="anthropic",
    )


def _result(**updates):
    result = ModelSwitchResult(
        success=True, new_model="claude-sonnet-4-6", target_provider="anthropic",
        provider_label="Anthropic",
        model_info=ModelInfo(
            id="claude-sonnet-4-6", name="Claude Sonnet 4.6", family="claude",
            provider_id="anthropic", reasoning=True, tool_call=True,
            attachment=True, input_modalities=("text", "image", "pdf"),
            context_window=1_000_000, max_output=64_000,
            cost_input=3.0, cost_output=15.0,
        ),
    )
    for key, value in updates.items():
        setattr(result, key, value)
    return result


def _stub_window(monkeypatch, ctx_len, marker=""):
    monkeypatch.setattr("gateway.run._load_gateway_config", lambda **_kw: {})

    async def resolve(*_args, **_kwargs):
        return ctx_len

    monkeypatch.setattr(
        "hermes_cli.model_switch.resolve_display_context_length_async", resolve)
    monkeypatch.setattr(
        "agent.context_pin.context_window_marker", lambda *_a, **_kw: marker)


@pytest.mark.asyncio
async def test_confirmation_notice_line_exact_and_plain_blockquote(tmp_path, monkeypatch):
    _stub_window(monkeypatch, 1_000_000)
    reply = await _runner()._model_switch_confirmation(
        _result(), _ctx(tmp_path), one_turn=False, picker=True)
    lines = reply.split("\n")
    assert lines[0] == "Model switched to `claude-sonnet-4-6`"
    assert lines[1] == (
        "> Anthropic · `claude-sonnet-4-6` · 1M context · $3/$15 per 1M · "
        "reasoning, tools, vision, PDF"
    )
    # Always visible: plain blockquote, never expandable/collapsible forms.
    assert "**>" not in reply and "||" not in reply and "<details" not in reply
    # Price lives only inside the notice line, never as its own headline.
    assert reply.count("$3/$15") == 1


@pytest.mark.asyncio
async def test_confirmation_fallback_window_falls_back_to_catalog(tmp_path, monkeypatch):
    """The resolver's generic fallback is not this model's window."""
    _stub_window(monkeypatch, 262_144, marker="fallback")
    reply = await _runner()._model_switch_confirmation(
        _result(), _ctx(tmp_path), one_turn=False, picker=True)
    assert "1M context" in reply and "256k" not in reply


@pytest.mark.asyncio
async def test_confirmation_unknown_model_omits_guessed_details(tmp_path, monkeypatch):
    _stub_window(monkeypatch, 262_144, marker="fallback")
    reply = await _runner()._model_switch_confirmation(
        _result(new_model="mystery-model", target_provider="custom",
                provider_label="Custom", model_info=None),
        _ctx(tmp_path), one_turn=False, picker=True)
    assert "> Custom · `mystery-model`" in reply
    assert "context" not in reply.split("\n")[1]
    assert "$" not in reply
