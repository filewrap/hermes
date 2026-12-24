"""Custom-provider pool as the one primary key store.

A globally-defined custom provider whose key lives only in the credential
pool must resolve that key under a group profile (pool candidacy unions the
global definitions, like the runtime does), ``key_env`` keys seed into the
pool on load, the dashboard endpoint save writes the pool, the picker probe
uses the pool credential first, a declared-but-missing key fails visibly
instead of sending the placeholder, an auth rotation promotes the next key
to primary, and one bounded force-retry lap clears benches per turn.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agent.runtime_scope import bind_profile_scope
from agent.secret_scope import is_multiplex_active, set_multiplex_active

POOL_KEY = "test-pool-key-0123456789"
OTHER_KEY = "test-other-key-0123456789"
ENV_KEY = "test-env-key-0123456789"
ENDPOINT = "https://api.example.test/v1"


@pytest.fixture
def homes(tmp_path, monkeypatch):
    launch = tmp_path / "launch-home"
    launch.mkdir()
    (tmp_path / "userhome").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(launch))
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "userhome")
    profile = launch / "profiles" / "gc-1001"
    profile.mkdir(parents=True)
    return launch, profile


@pytest.fixture
def multiplex_on():
    prev = is_multiplex_active()
    set_multiplex_active(True)
    try:
        yield
    finally:
        set_multiplex_active(prev)


def _pool_row(row_id, key, *, priority=0, source="manual", base_url=ENDPOINT, **extra):
    row = {
        "id": row_id, "label": row_id, "auth_type": "api_key", "priority": priority,
        "source": source, "access_token": key, "base_url": base_url,
    }
    row.update(extra)
    return row


def _write_auth(home: Path, pools: dict) -> None:
    (home / "auth.json").write_text(json.dumps({"credential_pool": pools}), encoding="utf-8")


def _read_auth(home: Path) -> dict:
    path = home / "auth.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _global_provider(launch: Path, slug="freepi", *, key_env=None, base_url=ENDPOINT):
    lines = ["providers:", f"  {slug}:", f"    base_url: {base_url}", "    model: m1"]
    if key_env:
        lines.append(f"    key_env: {key_env}")
    (launch / "config.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _group_profile(profile: Path, slug="freepi"):
    (profile / "config.yaml").write_text(
        f"model:\n  provider: {slug}\n  default: m1\n", encoding="utf-8")


def test_global_pool_only_provider_resolves_pool_key_under_group_profile(homes, multiplex_on):
    """Free Pi shape: definition global, key only in the pool, no key_env.
    The group profile must send the pool key, not the placeholder."""
    from agent.credential_pool import custom_provider_pool_key_candidates
    from agent.custom_entry_pool import named_custom_entry
    from hermes_cli.runtime_provider import resolve_runtime_provider

    launch, profile = homes
    _global_provider(launch)
    _write_auth(launch, {"freepi": [_pool_row("row1", POOL_KEY)]})
    _group_profile(profile)

    with bind_profile_scope(profile):
        assert named_custom_entry("freepi") is not None
        assert custom_provider_pool_key_candidates(ENDPOINT, "freepi") == ["freepi", "custom:freepi"]
        runtime = resolve_runtime_provider()

    assert runtime["api_key"] == POOL_KEY


def test_key_env_seeds_into_durable_slug_pool_on_load_idempotently(homes, multiplex_on):
    """Migration: a global entry's key_env (value only in launch .env) seeds
    an env row into the durable slug pool under a group profile; .env stays."""
    from agent.credential_pool import load_pool

    launch, profile = homes
    _global_provider(launch, key_env="FREEPI_API_KEY")
    (launch / ".env").write_text(f"FREEPI_API_KEY={ENV_KEY}\n", encoding="utf-8")
    _group_profile(profile)

    with bind_profile_scope(profile):
        pool = load_pool("freepi")
        chosen = pool.choose()
        assert chosen is not None and chosen.runtime_api_key == ENV_KEY
        again = load_pool("freepi")
        env_rows = [e for e in again.entries() if e.source == "env:FREEPI_API_KEY"]
        assert len(env_rows) == 1

    assert (launch / ".env").read_text(encoding="utf-8") == f"FREEPI_API_KEY={ENV_KEY}\n"
    # The seed lands in the global store, not a forked profile copy.
    global_rows = _read_auth(launch).get("credential_pool", {}).get("freepi", [])
    assert [r["source"] for r in global_rows] == ["env:FREEPI_API_KEY"]
    assert not _read_auth(profile).get("credential_pool", {}).get("freepi")


def test_dashboard_endpoint_key_writes_pool_and_clear_removes_only_its_row(homes):
    from hermes_cli.web_models import CustomEndpointUpdate
    from hermes_cli.web_routers.config_env import _apply_endpoint_key

    launch, _profile = homes
    _global_provider(launch)
    _write_auth(launch, {"freepi": [
        _pool_row("other-user", OTHER_KEY, priority=0, added_by="user-2"),
        _pool_row("stale-dash", "test-stale-key-0123456789", priority=1,
                  source="manual:dashboard", dashboard_endpoint="freepi"),
    ]})
    entry: dict = {"name": "freepi", "base_url": ENDPOINT}
    body = CustomEndpointUpdate(name="freepi", base_url=ENDPOINT, model="m1", api_key=POOL_KEY)
    _apply_endpoint_key(entry, body, "freepi", ENDPOINT, "freepi")

    rows = _read_auth(launch)["credential_pool"]["freepi"]
    by_id = {r["id"]: r for r in rows}
    assert "stale-dash" not in by_id  # replaced, not accumulated
    assert by_id["other-user"]["access_token"] == OTHER_KEY  # another user's key stays
    dash = [r for r in rows if r.get("source") == "manual:dashboard"]
    assert len(dash) == 1 and dash[0]["access_token"] == POOL_KEY
    assert dash[0]["base_url"] == ENDPOINT  # bound to the endpoint origin
    assert dash[0]["priority"] == 0  # the submitted key is primary
    assert entry.get("key_env")  # .env mirror kept for rollback/other readers

    clear = CustomEndpointUpdate(name="freepi", base_url=ENDPOINT, model="m1", api_key="")
    _apply_endpoint_key(entry, clear, "freepi", ENDPOINT, "freepi")
    rows = _read_auth(launch)["credential_pool"]["freepi"]
    assert [r["id"] for r in rows] == ["other-user"]
    assert "key_env" not in entry


def _models_server(expected_key):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append(self.headers.get("Authorization", ""))
            ok = seen[-1] == f"Bearer {expected_key}"
            body = json.dumps({"data": [{"id": "m1"}] if ok else []}).encode()
            self.send_response(200 if ok else 401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, seen


def test_listing_probe_uses_pool_credential_before_entry_key(homes, multiplex_on, monkeypatch):
    """The picker probe resolves the same pool credential first; the entry's
    stale key_env value must not be what goes on the wire."""
    import hermes_cli.providers as providers_mod
    from hermes_cli.model_switch import list_authenticated_providers

    monkeypatch.setattr("agent.models_dev.fetch_models_dev", dict)
    monkeypatch.setattr(providers_mod, "HERMES_OVERLAYS", {})
    server, thread, seen = _models_server(POOL_KEY)
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
        launch, profile = homes
        _global_provider(launch, key_env="FREEPI_API_KEY", base_url=base_url)
        (launch / ".env").write_text("FREEPI_API_KEY=test-stale-env-key-0123\n", encoding="utf-8")
        _write_auth(launch, {"freepi": [_pool_row("row1", POOL_KEY, base_url=base_url)]})
        _group_profile(profile)

        with bind_profile_scope(profile):
            rows = list_authenticated_providers(
                current_provider="freepi", current_base_url=base_url, current_model="m1",
                user_providers={"freepi": {
                    "base_url": base_url, "key_env": "FREEPI_API_KEY", "model": "m1"}},
                custom_providers=[], probe_custom_providers=True,
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    row = next((r for r in rows if r["slug"] == "freepi"), None)
    assert row is not None and row["models"] == ["m1"]
    assert seen and all(auth == f"Bearer {POOL_KEY}" for auth in seen)


def test_declared_missing_key_raises_plainly_keyless_keeps_placeholder(homes, multiplex_on, monkeypatch):
    from hermes_cli.auth import AuthError
    from hermes_cli.runtime_provider import resolve_runtime_provider

    launch, profile = homes
    monkeypatch.delenv("FREEPI_API_KEY", raising=False)
    _global_provider(launch, key_env="FREEPI_API_KEY")
    _group_profile(profile)
    with bind_profile_scope(profile):
        with pytest.raises(AuthError) as excinfo:
            resolve_runtime_provider()
    message = str(excinfo.value)
    assert "freepi" in message and "FREEPI_API_KEY" in message
    assert excinfo.value.code == "missing_api_key"

    # Truly keyless (no declared credential) keeps the placeholder, loopback or not.
    _global_provider(launch, slug="keyless", base_url="http://127.0.0.1:18991/v1")
    _group_profile(profile, slug="keyless")
    with bind_profile_scope(profile):
        runtime = resolve_runtime_provider()
    assert runtime["api_key"] == "no-key-required"


def _two_key_pool(homes, slug="acme"):
    from agent.credential_pool import load_pool

    launch, _profile = homes
    (launch / "config.yaml").write_text("model:\n  provider: openrouter\n", encoding="utf-8")
    _write_auth(launch, {slug: [
        _pool_row("k1", "test-key-one-0123456789", priority=0),
        _pool_row("k2", "test-key-two-0123456789", priority=1),
    ]})
    return load_pool(slug)


def test_auth_rotation_promotes_next_key_to_primary(homes):
    pool = _two_key_pool(homes)
    first = pool.select()
    assert first.id == "k1"
    nxt = pool.mark_exhausted_and_rotate(
        status_code=401, credential_id="k1", api_key_hint=first.runtime_api_key)
    assert nxt is not None and nxt.id == "k2"
    pool.reset_statuses()  # benches lifted: the promoted key stays primary
    assert pool.choose().id == "k2"


def test_quota_rotation_does_not_promote(homes):
    pool = _two_key_pool(homes)
    first = pool.select()
    nxt = pool.mark_exhausted_and_rotate(
        status_code=429, credential_id="k1", api_key_hint=first.runtime_api_key)
    assert nxt is not None and nxt.id == "k2"
    pool.reset_statuses()  # quota window reopened: original primary returns
    assert pool.choose().id == "k1"


class _FakeAgent:
    def __init__(self, pool):
        self._credential_pool = pool
        self.provider = "acme"
        self.requested_provider = "acme"
        self.base_url = ENDPOINT
        self.model = "m1"
        self._inflight_turn_id = "turn-1"
        self._credential_pool_revert_id = None
        first = pool.select()
        self.api_key = first.runtime_api_key
        self._credential_pool_entry_id = first.id

    def _swap_credential(self, entry):
        self.api_key = entry.runtime_api_key
        self._credential_pool_entry_id = entry.id
        return True


def test_force_retry_lap_once_per_turn_and_key_changes(homes):
    from agent.agent_runtime_helpers import recover_with_credential_pool
    from agent.error_classifier import FailoverReason

    pool = _two_key_pool(homes)
    agent = _FakeAgent(pool)

    def fail():
        recovered, _ = recover_with_credential_pool(
            agent, status_code=402, has_retried_429=False,
            classified_reason=FailoverReason.billing)
        return recovered

    assert fail() and agent._credential_pool_entry_id == "k2"  # lap 1 rotation
    assert fail() and agent._credential_pool_entry_id == "k1"  # all failed: force lap, key changes
    assert fail() and agent._credential_pool_entry_id == "k2"  # lap 2 rotation
    assert not fail()  # lap 2 exhausted: no second clear this turn
    agent._inflight_turn_id = "turn-2"
    assert fail() and agent._credential_pool_entry_id == "k1"  # next turn: one lap again


def test_configured_key_env_resolving_empty_is_logged(monkeypatch, caplog):
    """#67453: a declared ``key_env`` whose variable is unset used to be laundered silently into
    ``no-key-required`` and surface only as the provider's 403. A named remote entry now fails
    plainly naming the provider and variable; a keyless local block keeps the placeholder."""
    from hermes_cli import runtime_provider as rp

    monkeypatch.setattr(rp, "resolve_provider", lambda *a, **k: "custom")
    monkeypatch.setattr(rp, "load_config", lambda: {"custom_providers": [
        {"name": "scw", "base_url": "https://api.example.test/v1", "key_env": "UNSET_LLM_KEY", "model": "m"},
        {"name": "local", "base_url": "http://127.0.0.1:8080/v1", "model": "m"}]})
    monkeypatch.delenv("UNSET_LLM_KEY", raising=False)
    with caplog.at_level("WARNING", logger="hermes_cli.runtime_provider"):
        with pytest.raises(rp.AuthError) as excinfo:
            rp.resolve_runtime_provider(requested="custom:scw")
        assert "scw" in str(excinfo.value) and "UNSET_LLM_KEY" in str(excinfo.value)
        assert rp.resolve_runtime_provider(requested="custom:local")["api_key"] == "no-key-required"
    hits = [r for r in caplog.records if "UNSET_LLM_KEY" in r.getMessage()]
    assert len(hits) == 1 and "scw" in hits[0].getMessage()
