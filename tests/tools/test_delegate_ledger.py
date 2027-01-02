"""Delegation ledger (V3 item 11): SAVE/SHOW lane outcomes + spawn-gate admission.

Last outcome decides alive/dead, decayed death history decides trust
(probation probe), owner force wins after one warning, alternatives only
from the configured order, paid never silently chosen, fallback off means
stop/wait/ask plus a free-lane suggestion. No success scores anywhere.
"""

import time
from types import SimpleNamespace
from unittest.mock import patch

from agent.subagents import ledger
from agent.subagents.routes import TaskRoute
from agent.subagents.spawn import _apply_ledger_gate

NOW = time.time()


def _rec(provider="prov", model="model-a", status="failed", reason="rate_limit", at=NOW - 60, resets=None, kind="subagent"):
    row = {"provider": provider, "model": model, "status": status, "kind": kind, "at": at}
    if reason:
        row["failure_reason"] = reason
    if resets is not None:
        row["failure_resets_at"] = resets
    return row


class TestVerdict:
    def test_no_history_is_trusted(self):
        assert ledger.verdict_for([], "prov", "model-a", now=NOW).state == "trusted"

    def test_rate_limit_dead_until_reset_then_probation(self):
        records = [_rec(resets=NOW + 600)]
        assert ledger.verdict_for(records, "prov", "model-a", now=NOW).state == "dead"
        assert ledger.verdict_for(records, "prov", "model-a", now=NOW + 601).state == "probation"

    def test_rate_limit_without_reset_decays_after_window(self):
        records = [_rec(at=NOW - 1000)]
        assert ledger.verdict_for(records, "prov", "model-a", now=NOW).state == "probation"

    def test_many_deaths_then_one_answer_is_alive_on_probation(self):
        records = [_rec(at=NOW - 300 + i) for i in range(20)]
        records.append(_rec(status="completed", reason=None, at=NOW - 10))
        verdict = ledger.verdict_for(records, "prov", "model-a", now=NOW)
        assert verdict.state == "probation"
        assert verdict.last_status == "completed"

    def test_old_deaths_decay_to_trusted(self):
        records = [_rec(at=NOW - 6 * 3600), _rec(at=NOW - 6 * 3600 + 60),
                   _rec(status="completed", reason=None, at=NOW - 60)]
        assert ledger.verdict_for(records, "prov", "model-a", now=NOW).state == "trusted"

    def test_provider_answered_failure_is_alive_evidence(self):
        records = [_rec(reason="context_overflow")]
        assert ledger.verdict_for(records, "prov", "model-a", now=NOW).state == "trusted"


class TestSaveShow:
    def test_roundtrip_and_nanobot_trace(self, tmp_path):
        assert ledger.record_outcome("Prov", "model-a", "completed", home=tmp_path, now=NOW - 10)
        assert ledger.record_outcome("prov", "model-a", "failed", failure_reason="rate_limit",
                                     failure_resets_at=NOW + 600, kind="nanobot", home=tmp_path, now=NOW)
        assert not ledger.record_outcome("prov", "model-a", "interrupted", home=tmp_path, now=NOW)
        records = ledger.read_records(tmp_path)
        assert [r["kind"] for r in records] == ["subagent", "nanobot"]
        rows = ledger.show_summary(tmp_path, now=NOW)
        assert rows[0]["state"] == "dead"
        assert rows[0]["last_failure_reason"] == "rate_limit"
        assert "score" not in rows[0]

    def test_suggestion_is_free_and_not_dead(self, tmp_path):
        records = [
            _rec(model="free-one:free", status="completed", reason=None, at=NOW - 500),
            _rec(model="paid-one", status="completed", reason=None, at=NOW - 400),
            _rec(model="free-dead:free", at=NOW - 300, resets=NOW + 600),
            _rec(at=NOW - 60, resets=NOW + 600),
        ]
        assert ledger.suggest_free_lane(records, exclude=("prov", "model-a"), home=tmp_path, now=NOW) == (
            "prov", "free-one:free")


def _parent(tmp_path):
    return SimpleNamespace(
        provider="prov", model="model-a", _fallback_chain=None,
        persistence=SimpleNamespace(scope=SimpleNamespace(profile_dir=tmp_path)))


def _route(model="model-a", chain=None):
    return TaskRoute(
        creds={"provider": "prov", "model": model, "base_url": None, "api_key": None, "api_mode": None},
        routing_cfg={"fallback_providers": chain} if chain is not None else {})


def _seed_dead(tmp_path):
    ledger.record_outcome("prov", "model-a", "failed", failure_reason="rate_limit",
                          failure_resets_at=NOW + 3600, home=tmp_path, now=NOW - 60)
    ledger.record_outcome("prov", "free-one:free", "completed", home=tmp_path, now=NOW - 120)


def _gate(tmp_path, tasks, routes, cfg=None, *, fallback_on=False, top_model=None):
    with patch("agent.last_used_route.auto_fallback_enabled", return_value=fallback_on), \
            patch("agent.subagents.spawn._get_worker_models", return_value=[]), \
            patch("agent.subagents.spawn._get_worker_model_fallback", return_value=True):
        return _apply_ledger_gate(tasks, routes, _parent(tmp_path), cfg or {}, top_model=top_model)


class TestGate:
    def test_dead_lane_fallback_off_stops_with_suggestion(self, tmp_path):
        _seed_dead(tmp_path)
        routes, notes = _gate(tmp_path, [{"goal": "do the thing please"}], [_route()], fallback_on=False)
        assert routes[0].error and "not started" in routes[0].error
        assert "Auto-fallback is off" in routes[0].error
        assert "SUGGESTION" in routes[0].error and "free-one:free" in routes[0].error
        assert "only if the owner says yes" in routes[0].error
        assert notes == []

    def test_owner_force_wins_after_one_warning(self, tmp_path):
        _seed_dead(tmp_path)
        routes, notes = _gate(tmp_path, [{"goal": "do the thing please", "model": "model-a"}],
                              [_route()], fallback_on=False)
        assert routes[0].error is None
        assert len(notes) == 1 and "owner force" in notes[0] and "dead" in notes[0]

    def test_probation_admits_one_probe_only(self, tmp_path):
        for i in range(5):
            ledger.record_outcome("prov", "model-a", "failed", failure_reason="server_error",
                                  home=tmp_path, now=NOW - 300 + i)
        ledger.record_outcome("prov", "model-a", "completed", home=tmp_path, now=NOW - 10)
        tasks = [{"goal": "first task here"}, {"goal": "second task here"}]
        routes, notes = _gate(tmp_path, tasks, [_route(), _route()])
        assert routes[0].error is None
        assert routes[1].error and "probe" in routes[1].error
        assert any("probe" in n for n in notes)

    def test_dead_lane_reroutes_to_configured_free_alternative(self, tmp_path):
        _seed_dead(tmp_path)
        chain = [{"provider": "prov", "model": "paid-one"}, {"provider": "prov", "model": "free-one:free"}]
        creds = {"provider": "prov", "model": "free-one:free", "base_url": "x", "api_key": "k", "api_mode": None}
        with patch("agent.subagents.spawn._resolve_delegation_credentials", return_value=creds):
            routes, notes = _gate(tmp_path, [{"goal": "do the thing please"}], [_route(chain=chain)],
                                  fallback_on=True)
        assert routes[0].error is None
        assert routes[0].creds["model"] == "free-one:free"
        assert any("rerouted" in n for n in notes)

    def test_paid_alternative_never_silently_chosen(self, tmp_path):
        _seed_dead(tmp_path)
        chain = [{"provider": "prov", "model": "paid-one"}]
        routes, _ = _gate(tmp_path, [{"goal": "do the thing please"}], [_route(chain=chain)], fallback_on=True)
        assert routes[0].error and "not free-marked" in routes[0].error and "paid-one" in routes[0].error

    def test_trusted_lane_untouched(self, tmp_path):
        ledger.record_outcome("prov", "model-a", "completed", home=tmp_path, now=NOW - 10)
        routes, notes = _gate(tmp_path, [{"goal": "do the thing please"}], [_route()])
        assert routes[0].error is None and notes == []


class TestNanobotRetention:
    def test_nanobot_trace_pruned_after_48h_subagent_kept(self, tmp_path):
        old = NOW - 49 * 3600
        assert ledger.record_outcome("prov", "model-a", "completed", kind="nanobot",
                                     home=tmp_path, now=old)
        assert ledger.record_outcome("prov", "model-a", "completed", home=tmp_path, now=old)
        # Read path: expired nanobot line never reads back, subagent line stays.
        assert [r["kind"] for r in ledger.read_records(tmp_path)] == ["subagent"]
        # Write path: next record physically prunes it from the file.
        assert ledger.record_outcome("prov", "model-b", "completed", kind="nanobot",
                                     home=tmp_path, now=NOW)
        import json
        rows = json.loads((tmp_path / ledger.LEDGER_FILENAME).read_text())["records"]
        assert [(r["kind"], r["model"]) for r in rows] == [
            ("subagent", "model-a"), ("nanobot", "model-b")]
