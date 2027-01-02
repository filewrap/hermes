"""debate tool: registration, unset guidance, mocked run through registry."""
import json
from types import SimpleNamespace

import tools.debate_tool
from gateway.debate import set_debate_route
from tools.registry import registry


def test_debate_tool_registered_with_toolset():
    entry = registry.get_entry("debate")
    assert entry is not None
    assert entry.toolset == "debate"
    from tools.toolsets import TOOLSETS, _HERMES_CORE_TOOLS

    assert "debate" in TOOLSETS["debate"]["tools"]
    assert "debate" in _HERMES_CORE_TOOLS


def test_debate_tool_unset_points_to_screen(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("debate: {}\n")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    result = json.loads(tools.debate_tool.debate(topic="Adopt it"))
    assert "Settings → Debate (Beta)" in result["error"]
    assert "Modify For" in result["error"]


def test_debate_tool_runs_with_mocked_aux(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("debate: {}\n")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    set_debate_route(tmp_path, "for", "prov-a", "model-for")
    set_debate_route(tmp_path, "against", "prov-b", "model-against")

    import gateway.debate as debate_module

    calls = []

    async def fake_call(provider, model, messages, timeout):
        calls.append((provider, model))
        return f"speech {model}"

    monkeypatch.setattr(debate_module, "_aux_call", fake_call)
    parent = SimpleNamespace(provider="prov-main", model="main-model")
    result = json.loads(tools.debate_tool.debate(
        topic="Adopt it", rounds=1, parent_agent=parent))
    # Judge is the main model when no judge is configured.
    assert calls == [("prov-a", "model-for"), ("prov-b", "model-against"),
                     ("prov-main", "main-model")]
    assert result["status"] == "complete"
    assert result["verdict"] == "speech main-model"
    assert list((tmp_path / "debates").glob("*.md"))
