"""Behaviour contracts for the bundled billion-context context engine."""

import copy
import json

import pytest

from plugins.context_engine import configured_engine, discover_context_engines, load_context_engine


def fake_summarizer(system, user):
    words = user.split()
    return ("Fold summary covering: " + " ".join(words[:40]) +
            " Decisions, exact values and open objectives preserved in this block.")


def make_engine(tmp_path, **cfg):
    engine = load_context_engine("billion-context")
    assert engine is not None
    base = {"growth_tokens": 2000, "min_fold_tokens": 500,
            "preserve_recent_messages": 3, "preserve_recent_tokens": 200,
            "protect_first_n": 2}
    base.update(cfg)
    engine._config_override = base
    engine._cfg = {**engine._cfg, **base}
    engine._summarizer = fake_summarizer
    engine._store = None
    engine._store_path = tmp_path / "folds.db"
    engine.on_session_start("test-session")
    engine.update_model("test-model", 128000)
    return engine


def build_messages(turns=30, chars=800, marker="alpha"):
    messages = [{"role": "system", "content": "system prompt stable head"}]
    for i in range(turns):
        messages.append({"role": "user", "content": f"{marker} user turn {i} " + "x" * chars})
        messages.append({"role": "assistant", "content": f"{marker} assistant turn {i} " + "y" * chars})
    return messages


class TestSelection:
    def test_discovered_and_loadable(self):
        names = [name for name, _desc, _avail in discover_context_engines()]
        assert "billion-context" in names
        engine = load_context_engine("billion-context")
        assert engine is not None and engine.name == "billion-context"

    def test_default_stays_native(self):
        assert configured_engine({}) == "compressor"
        assert configured_engine({"context": {"engine": "billion-context"}}) == "billion-context"
        assert configured_engine({"context": {"engine": "compressor"}}) == "compressor"


class TestAutomaticFold:
    def test_cadence_fold_without_agent_tool(self, tmp_path):
        engine = make_engine(tmp_path)
        messages = build_messages()
        head_before = copy.deepcopy(messages[:3])
        assert engine.should_compress_preflight(messages) is True
        folded = engine.compress(messages)
        assert len(folded) < len(messages)
        assert folded[:3] == head_before  # protected head byte-stable
        assert any("[billion-context fold b" in str(m.get("content")) for m in folded)
        assert folded[-3:] == messages[-3:]  # recent tail preserved

    def test_knob_changes_behaviour(self, tmp_path):
        messages = build_messages(turns=10)
        lazy = make_engine(tmp_path, growth_tokens=10_000_000)
        assert lazy.should_compress_preflight(messages) is False
        eager = make_engine(tmp_path, growth_tokens=1000)
        assert eager.should_compress_preflight(messages) is True

    def test_reversible_byte_exact_and_searchable(self, tmp_path):
        engine = make_engine(tmp_path)
        messages = build_messages(marker="zebraquark")
        folded = engine.compress(messages)
        expanded = engine.expand_messages(folded, full=True)
        assert expanded == messages
        hits = json.loads(engine.handle_tool_call("search_context", {"query": "zebraquark"}))
        assert hits["hits"], "folded content must be searchable"
        block_id = hits["hits"][0]["block_id"]
        restored = json.loads(engine.handle_tool_call("decompress", {"block_id": block_id}))
        assert restored["messages"]
        assert all(m in messages for m in restored["messages"])

    def test_summary_failure_falls_back_reversibly(self, tmp_path):
        engine = make_engine(tmp_path)
        engine._summarizer = lambda s, u: (_ for _ in ()).throw(RuntimeError("aux down"))
        messages = build_messages()
        folded = engine.compress(messages)
        assert len(folded) < len(messages)
        assert engine.expand_messages(folded, full=True) == messages

    def test_summary_failure_no_fallback_leaves_context(self, tmp_path):
        engine = make_engine(tmp_path, fallback_on_summary_error=False)
        engine._summarizer = lambda s, u: (_ for _ in ()).throw(RuntimeError("aux down"))
        messages = build_messages()
        assert engine.compress(messages) == messages

    def test_compaction_boundary_keeps_cadence_baseline(self, tmp_path):
        engine = make_engine(tmp_path)
        messages = build_messages()
        folded = engine.compress(messages)
        # Host re-fires on_session_start after a committed compaction.
        engine.on_session_start("test-session", boundary_reason="compression",
                                old_session_id="test-session")
        assert engine.should_compress_preflight(folded) is False
        engine.bind_session_state(session_id="rotated-session")
        assert engine._session_id == "rotated-session"

    def test_status_measurable(self, tmp_path):
        engine = make_engine(tmp_path)
        engine.compress(build_messages())
        status = engine.get_status()
        assert status["folds_total"] >= 1
        assert status["tokens_saved"] > 0
        assert status["originals_kept"] > 0
        assert status["growth_tokens"] == 2000


class TestTiersAndSwitching:
    def test_tiers_distill_folds(self, tmp_path):
        engine = make_engine(tmp_path, growth_tokens=1000, tier_trigger_multiplier=0.5)
        messages = build_messages(turns=8)
        for round_no in range(14):
            for i in range(6):
                messages.append({"role": "user", "content": f"round {round_no} user {i} " + "x" * 700})
                messages.append({"role": "assistant", "content": f"round {round_no} asst {i} " + "y" * 700})
            if engine.should_compress_preflight(messages):
                messages = engine.compress(messages)
        status = engine.get_status()
        assert status["folds_by_tier"]["2"] >= 1 or status["folds_total"] >= 3
        # Everything ever folded is still recoverable.
        expanded = engine.expand_messages(messages, full=True)
        assert len(expanded) > len(messages)

    def test_switch_billion_to_native_history_readable(self, tmp_path):
        from agent.context_compressor import ContextCompressor

        engine = make_engine(tmp_path)
        messages = build_messages()
        folded = engine.compress(messages)
        # Native engine can read/operate on history containing fold carriers.
        native = ContextCompressor(model="test", quiet_mode=True, config_context_length=128000)
        assert native.has_content_to_compress(folded) in (True, False)
        # And expansion restores the exact pre-fold history for native.
        assert engine.expand_messages(folded, full=True) == messages

    def test_switch_native_to_billion_on_existing_history(self, tmp_path):
        engine = make_engine(tmp_path)
        messages = build_messages()
        messages.insert(3, {"role": "user", "content": "[CONTEXT SUMMARY]: earlier native summary of setup work."})
        folded = engine.compress(messages)
        assert any("[billion-context fold b" in str(m.get("content")) for m in folded)
        assert engine.expand_messages(folded, full=True) == messages


def simulate(engine, window, turns=260):
    """Long-session simulation: append turns, fold automatically, track size."""
    from plugins.context_engine import load_context_engine as _load  # noqa: F401

    messages = [{"role": "system", "content": "stable system head " + "s" * 2000},
                {"role": "user", "content": "first user objective: ship the thing"},
                {"role": "assistant", "content": "acknowledged"}]
    head_fp = engine.head_fingerprint(messages)
    peak = 0
    sizes = []
    for i in range(turns):
        messages.append({"role": "user", "content": f"turn {i} request marker{i} " + "x" * 1600})
        messages.append({"role": "assistant", "content": f"turn {i} result " + "y" * 1600})
        if engine.should_compress_preflight(messages):
            messages = engine.compress(messages)
        size = sum(len(str(m.get("content") or "")) // 4 for m in messages)
        peak = max(peak, size)
        sizes.append(size)
    expanded = engine.expand_messages(messages, full=True)
    return {
        "window": window, "peak_tokens": peak, "final_tokens": sizes[-1],
        "final_messages": len(messages), "expanded_messages": len(expanded),
        "head_stable": engine.head_fingerprint(messages) == head_fp,
        "status": engine.get_status(),
    }


@pytest.mark.parametrize("window,growth", [(128000, 50000), (272000, 50000), (1000000, 50000),
                                           (4000000, 50000), (4000000, 250000),
                                           (128000, 20000), (272000, 100000)])
def test_long_session_simulation_bounded(tmp_path, window, growth):
    engine = make_engine(tmp_path, growth_tokens=growth, min_fold_tokens=5000,
                         preserve_recent_tokens=5000)
    engine.update_model("test-model", window)
    result = simulate(engine, window, turns=max(260, growth // 400))
    assert result["peak_tokens"] < window
    assert result["head_stable"] is True
    assert result["expanded_messages"] > result["final_messages"]
    assert result["status"]["folds_total"] >= 1
