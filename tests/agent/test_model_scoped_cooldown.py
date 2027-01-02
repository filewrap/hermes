"""Cooldowns belong to the refused model, not the key, on every provider.

A quota/rate failure for one model must leave the same key selectable for a
sibling model. Only an auth rejection benches the credential itself.
"""
import json

import pytest

KEY = "fixture-key"
MODEL_A = "gpt-6.2-sol-free"
MODEL_B = "gpt-6.2-astra-free"


@pytest.fixture
def pool(tmp_path, monkeypatch):
    root = tmp_path / "hermes-root"
    root.mkdir()
    (tmp_path / "fakehome").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "fakehome"))
    monkeypatch.setenv("HERMES_HOME", str(root))
    import hermes_constants
    hermes_constants._default_hermes_root_memo = None  # type: ignore[attr-defined]
    (root / "auth.json").write_text(json.dumps({"credential_pool": {"custom:pirouter": [{
        "id": "seat", "label": "seat", "auth_type": "api_key", "priority": 0,
        "source": "manual", "access_token": KEY,
        "base_url": "https://api.pirouter.ai/v1",
    }]}}))
    from agent.credential_pool import load_pool
    return load_pool("custom:pirouter")


@pytest.mark.parametrize("status_code, failure_reason", [
    (429, "rate_limit"),
    (429, "billing"),
    (402, "billing"),
    (503, "overloaded"),
])
def test_non_auth_cooldown_is_model_scoped(pool, status_code, failure_reason):
    from agent.credential_pool import load_pool

    pool.mark_exhausted_and_rotate(
        status_code=status_code,
        error_context={"message": "This model's quota window has ended."},
        api_key_hint=KEY,
        failure_reason=failure_reason,
        model=MODEL_A,
    )

    entry = pool.entries()[0]
    assert entry.last_status is None
    assert set(entry.model_cooldowns or {}) == {MODEL_A}
    assert pool.select(model=MODEL_A) is None
    selected = pool.select(model=MODEL_B)
    assert selected is not None and selected.runtime_api_key == KEY

    fresh = load_pool("custom:pirouter")
    assert fresh.select(model=MODEL_A) is None
    assert fresh.select(model=MODEL_B) is not None


@pytest.mark.parametrize("status_code, failure_reason", [(401, "auth"), (403, "auth")])
def test_auth_failure_still_benches_the_key(pool, status_code, failure_reason):
    from agent.credential_pool import STATUS_EXHAUSTED

    pool.mark_exhausted_and_rotate(
        status_code=status_code,
        api_key_hint=KEY,
        failure_reason=failure_reason,
        model=MODEL_A,
    )

    entry = pool.entries()[0]
    assert entry.last_status == STATUS_EXHAUSTED
    assert not entry.model_cooldowns
    assert pool.select(model=MODEL_B) is None
