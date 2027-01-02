"""Provider health daemon (beta): staggered added/custom checks, dead-mark rules."""
import json
from plugins.platforms.telegram import provider_health as health
from plugins.platforms.telegram import provider_health_daemon as daemon


def _result(slug, status, verdict=None):
    target = health.Target(slug=slug, name=slug, style="openai",
                           base_url="https://example.test/v1", api_key="key-1")
    endpoint = health.Endpoint("Model list", "GET", "https://example.test/v1/models",
                               primary=True, models=True)
    result = health.EndpointResult(endpoint=endpoint, status=status, elapsed=0.1)
    if verdict is None:
        verdict = "ok" if status == 200 else "dead" if status in {401, 403} else "issue"
    return health.ProviderResult(target=target, verdict=verdict, reason=f"HTTP {status}",
                                 elapsed=0.1, endpoints=[result], primary_attempts=1)


def _daemon(tmp_path, targets, statuses, badges):
    calls = []

    def probe(target):
        calls.append(target["slug"])
        status = statuses[target["slug"]]
        result = _result(target["slug"], status)
        result.target.api_key = target.get("api_key", "key-1")
        return result

    return daemon.HealthDaemon(
        tmp_path, targets=lambda: targets, probe=probe,
        badge_writer=lambda *args: badges.append(args)), calls


def test_daemon_beta_default_off(tmp_path):
    assert daemon.daemon_enabled(tmp_path) is False
    (tmp_path / "config.yaml").write_text(
        "platforms:\n  telegram:\n    provider_health_daemon: true\n")
    assert daemon.daemon_enabled(tmp_path) is True


def test_enumerate_added_and_custom_only(tmp_path):
    (tmp_path / "auth.json").write_text(json.dumps({"credential_pool": {
        "openrouter": [{"id": "a", "access_token": "k"}],
        "empty-provider": [],
    }}))
    (tmp_path / "config.yaml").write_text(
        "custom_providers:\n"
        "  - name: My Endpoint\n"
        "    base_url: https://example.test/v1\n"
        "    api_key: custom-key\n")
    targets = daemon.enumerate_targets(tmp_path)
    assert {t["slug"] for t in targets} == {"openrouter", "custom:my-endpoint"}
    custom = next(t for t in targets if t["slug"].startswith("custom:"))
    assert custom["custom"] is True
    assert custom["base_url"] == "https://example.test/v1"


def test_checks_are_staggered_and_record_times(tmp_path):
    targets = [{"slug": f"p{i}", "name": f"P{i}", "api_key": "key-1"} for i in range(4)]
    badges = []
    worker, calls = _daemon(tmp_path, targets, {f"p{i}": 200 for i in range(4)}, badges)
    worker.run_once(now=1000.0)
    assert calls == ["p0"]  # first check now, the rest staggered, never a burst
    worker.run_once(now=1000.0 + daemon.STAGGER_STEP_SECONDS * 3)
    assert calls == ["p0", "p1", "p2", "p3"]
    record = worker.records()["p0"]
    assert record["last_checked_at"] == 1000.0
    assert record["last_accessible_at"] == 1000.0
    assert record["last_healthy_at"] == 1000.0
    assert record["issue_since"] is None
    assert record["next_check_at"] == 1000.0 + daemon.CHECK_INTERVAL_SECONDS
    assert badges and badges[0][2] == "ok"


def test_issue_times_and_no_dead_mark_for_500(tmp_path):
    targets = [{"slug": "p0", "name": "P0", "api_key": "key-1"}]
    badges = []
    worker, _calls = _daemon(tmp_path, targets, {"p0": 500}, badges)
    worker.run_once(now=1000.0)
    record = worker.records()["p0"]
    assert record["issue_since"] == 1000.0
    assert record["last_issue_at"] == 1000.0
    assert record["last_accessible_at"] == 1000.0  # answered, but unhealthy
    assert record["last_healthy_at"] is None
    assert record["dead_marked_at"] is None
    assert record["next_check_at"] == 1000.0 + daemon.CHECK_INTERVAL_SECONDS


def test_dead_mark_rare_recheck_and_credential_change_reset(tmp_path):
    targets = [{"slug": "p0", "name": "P0", "api_key": "key-1"}]
    badges = []
    worker, calls = _daemon(tmp_path, targets, {"p0": 401}, badges)
    worker.run_once(now=1000.0)
    record = worker.records()["p0"]
    assert record["dead_marked_at"] == 1000.0
    assert record["next_check_at"] == 1000.0 + daemon.DEAD_RECHECK_SECONDS
    assert daemon.DEAD_RECHECK_SECONDS > daemon.CHECK_INTERVAL_SECONDS * 4
    assert badges[-1][2] == "dead" and badges[-1][3] == 401

    # Normal interval passing does not recheck a dead-marked provider.
    worker.run_once(now=1000.0 + daemon.CHECK_INTERVAL_SECONDS)
    assert calls == ["p0"]

    # A credential change resets the dead mark and rechecks promptly.
    targets[0]["api_key"] = "key-2"
    worker.run_once(now=1000.0 + daemon.CHECK_INTERVAL_SECONDS + 1)
    assert calls == ["p0", "p0"]
    assert any(b[2] == "clear" for b in badges)


def test_404_is_an_issue_never_a_dead_key_and_recovery_clears_it(tmp_path):
    targets = [{"slug": "p0", "name": "P0", "api_key": "key-1"}]
    statuses = {"p0": 404}
    badges = []
    worker, _calls = _daemon(tmp_path, targets, statuses, badges)
    worker.run_once(now=1000.0)
    record = worker.records()["p0"]
    assert record["dead_marked_at"] is None  # path problem, key not dead
    assert record["issue_since"] == 1000.0
    assert record["next_check_at"] == 1000.0 + daemon.CHECK_INTERVAL_SECONDS
    statuses["p0"] = 200
    worker.run_once(now=1000.0 + daemon.CHECK_INTERVAL_SECONDS)
    record = worker.records()["p0"]
    assert record["dead_marked_at"] is None
    assert record["issue_since"] is None
    assert record["last_healthy_at"] == 1000.0 + daemon.CHECK_INTERVAL_SECONDS
    assert badges[-1][2] == "ok"


def test_records_persist_without_key_material(tmp_path):
    targets = [{"slug": "p0", "name": "P0", "api_key": "super-secret-key"}]
    worker, _calls = _daemon(tmp_path, targets, {"p0": 200}, [])
    worker.run_once(now=1000.0)
    saved = (tmp_path / daemon.STORE_FILENAME).read_text()
    assert "super-secret-key" not in saved
    reloaded = daemon.HealthDaemon(tmp_path, targets=lambda: targets,
                                   probe=lambda t: _result("p0", 200),
                                   badge_writer=lambda *a: None)
    assert reloaded.records()["p0"]["last_healthy_at"] == 1000.0
