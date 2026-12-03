"""``record_notice=False`` read-only lookups must not disturb the one-shot fallback notice.

``/status`` resolves the session runtime from any thread with ``record_notice=False``
(#74349): the runner-wide ``_pre_agent_fallback_notice`` belongs to one turn, so a
read-only lookup must neither clear another chat's pending notice nor leave one of
its own. Regression: the fork's stale ``GatewayTurnMixin`` duplicate of
``_resolve_session_agent_runtime`` had no ``record_notice`` parameter at all, so the
``/status`` lookup raised ``TypeError`` instead of resolving.
"""

import threading

import gateway.run as gateway_run


def _make_runner():
    runner = object.__new__(gateway_run.GatewayRunner)
    runner._session_model_overrides = {}
    runner._service_tier = None
    runner._agent_cache = {}
    runner._agent_cache_lock = threading.Lock()
    return runner


def _patch_resolution(monkeypatch):
    monkeypatch.setattr(gateway_run, "_resolve_gateway_model", lambda cfg=None: "openrouter/x")
    monkeypatch.setattr(
        gateway_run,
        "_resolve_runtime_agent_kwargs",
        lambda: {
            "provider": "openrouter",
            "api_key": "x",
            "base_url": "https://openrouter.ai/api/v1",
            "api_mode": "chat_completions",
        },
    )


def test_record_notice_false_leaves_pending_notice_alone(monkeypatch):
    runner = _make_runner()
    _patch_resolution(monkeypatch)
    runner._pre_agent_fallback_notice = "another turn's notice"

    model, _ = runner._resolve_session_agent_runtime(
        session_key="agent:main:discord:dm:123", user_config={}, record_notice=False)

    assert model == "openrouter/x"
    assert runner._pre_agent_fallback_notice == "another turn's notice"


def test_record_notice_true_clears_pending_notice(monkeypatch):
    runner = _make_runner()
    _patch_resolution(monkeypatch)
    runner._pre_agent_fallback_notice = "stale notice"

    runner._resolve_session_agent_runtime(
        session_key="agent:main:discord:dm:123", user_config={})

    assert runner._pre_agent_fallback_notice is None
