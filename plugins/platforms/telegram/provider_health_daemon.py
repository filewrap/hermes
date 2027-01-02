"""Provider health daemon (Beta, ``platforms.telegram.provider_health_daemon``).

Off by default. When the owner turns the beta on, a background loop keeps
checking only added providers (credential-pool entries) and custom
providers (configured endpoints) — never the whole catalog — one at a
time, staggered, instead of only on-demand Provider Health taps.

Each check is the Instant pulse (model-list endpoint) from
``provider_health``. Results record accessibility / health / issue times
in ``provider-health-daemon.json`` under the profile home (fingerprints
only, never key material) and feed the provider badge/tag store: the
credential pool entry's ``last_status`` / ``last_error_*`` fields that the
Providers card renders as key-error badges.

Dead-mark rule: a primary 401/403 (auth only; a 404 is a path problem, never
a dead key) dead-marks the credential (pool tag
``exhausted`` with the rare-recheck time as its reset, so the pool's
dead-manual prune can never delete the key) and the provider is then
rechecked only rarely. A credential change resets the dead mark at once
and rechecks promptly. Recovery clears the tag and the issue clock.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

SETTING_KEY = "provider_health_daemon"
STORE_FILENAME = "provider-health-daemon.json"
CHECK_INTERVAL_SECONDS = 30 * 60
DEAD_RECHECK_SECONDS = 6 * 60 * 60
STAGGER_STEP_SECONDS = 60
LOOP_TICK_SECONDS = 30
DEAD_STATUSES = frozenset({401, 403})
_DAEMON_REASON_PREFIX = "health_daemon_dead_"


def daemon_enabled(home: Any) -> bool:
    """Profile-wide beta flag; False when unset or unreadable (default off)."""
    try:
        from hermes_cli.config import read_user_config_raw

        config = read_user_config_raw(Path(home) / "config.yaml")
        platforms = config.get("platforms") if isinstance(config, dict) else None
        telegram = platforms.get("telegram") if isinstance(platforms, dict) else None
        return bool(telegram.get(SETTING_KEY, False)) if isinstance(telegram, dict) else False
    except Exception:
        logger.debug("Could not read provider-health-daemon setting", exc_info=True)
        return False


def _fingerprint(api_key: str) -> str:
    return hashlib.sha256(str(api_key or "").encode()).hexdigest()[:16] if api_key else ""


def enumerate_targets(home: Any) -> list[dict[str, Any]]:
    """Added (credential-pool) + custom (configured endpoint) providers only."""
    home = Path(home)
    targets: dict[str, dict[str, Any]] = {}
    try:
        auth = json.loads((home / "auth.json").read_text(encoding="utf-8"))
        pool = auth.get("credential_pool") if isinstance(auth, dict) else None
        if isinstance(pool, dict):
            for slug, entries in pool.items():
                if isinstance(entries, list) and entries:
                    tokens = [str(e.get("access_token") or e.get("agent_key") or "")
                              for e in entries if isinstance(e, dict)]
                    targets[str(slug)] = {
                        "slug": str(slug), "name": str(slug),
                        "custom": str(slug).startswith("custom:"),
                        "ready": True, "configured": True,
                        # In-memory only: change detection + badge matching.
                        "api_key": next((t for t in tokens if t), ""),
                        "credential_material": "\0".join(tokens),
                    }
    except Exception:
        logger.debug("Health daemon pool enumeration failed", exc_info=True)
    try:
        from hermes_cli.config import get_compatible_custom_providers, read_user_config_raw
        from hermes_cli.providers import custom_provider_slug

        config = read_user_config_raw(home / "config.yaml")
        for entry in get_compatible_custom_providers(config):
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or entry.get("provider_key") or "").strip()
            if not name:
                continue
            slug = custom_provider_slug(name, str(entry.get("provider_key") or ""))
            target = targets.setdefault(slug, {
                "slug": slug, "name": name, "custom": True,
                "ready": True, "configured": True,
            })
            target.update({
                "name": name, "custom": True,
                "base_url": str(entry.get("base_url") or ""),
                "api_key": str(entry.get("api_key") or ""),
                "default_model": str(entry.get("model") or ""),
                "api_mode": str(entry.get("api_mode") or ""),
            })
    except Exception:
        logger.debug("Health daemon custom enumeration failed", exc_info=True)
    return [targets[slug] for slug in sorted(targets)]


def _default_probe(home: Path, target: dict[str, Any]) -> Any:
    """Resolve + Instant-probe one target inside the owning profile scope."""
    from plugins.platforms.telegram import provider_health

    def run() -> Any:
        resolved = provider_health.resolve_target(target)
        if not resolved.base_url and target.get("base_url"):
            resolved.base_url = str(target["base_url"])
            resolved.style = provider_health.classify_style(
                resolved.slug, str(target.get("api_mode") or ""),
                resolved.base_url, resolved.auth_type)
        if not resolved.api_key and target.get("api_key"):
            resolved.api_key = str(target["api_key"])
        if target.get("custom"):
            resolved.probe_without_key = True
        return provider_health.probe_target(resolved, "instant")

    try:
        from gateway.run import _profile_runtime_scope

        with _profile_runtime_scope(home):
            return run()
    except Exception:
        logger.debug("Health daemon profile scope unavailable", exc_info=True)
        return run()


def _pool_badge_writer(home: Path) -> Callable[..., None]:
    """Feed a verdict into the credential-pool badge/tag fields.

    Dead-mark writes ``exhausted`` + ``health_daemon_dead_<status>`` with
    the rare-recheck time as reset: the Providers card shows the 401/403
    badge and rotation benches the key until recheck, but the pool's
    dead-manual prune (which deletes STATUS_DEAD manual keys) never fires.
    ``ok``/``clear`` remove only tags this daemon wrote.
    """

    def write(slug: str, api_key: str, verdict: str,
              status: Optional[int], now: float, next_check: float) -> None:
        try:
            from gateway.run import _profile_runtime_scope

            with _profile_runtime_scope(home):
                _write_pool_tag(slug, api_key, verdict, status, now, next_check)
        except Exception:
            logger.debug("Health daemon badge write failed for %s", slug, exc_info=True)

    return write


def _write_pool_tag(slug: str, api_key: str, verdict: str,
                    status: Optional[int], now: float, next_check: float) -> None:
    from dataclasses import replace

    from agent.credential_pool import load_pool, persist_pool_entries

    pool = load_pool(slug)
    entries = pool.entries()
    if not entries:
        return
    entry_id = pool.entry_id_for_api_key(api_key) if api_key else None
    entry = next((e for e in entries if e.id == entry_id), None)
    if entry is None and len(entries) == 1:
        entry = entries[0]
    if entry is None:
        return  # never tag a guessed credential among several
    reason = str(getattr(entry, "last_error_reason", "") or "")
    if verdict == "dead":
        updated = replace(
            entry, last_status="exhausted", last_status_at=now,
            last_error_code=status,
            last_error_reason=f"{_DAEMON_REASON_PREFIX}{status}",
            last_error_message="Provider health daemon dead-mark",
            last_error_reset_at=next_check)
    elif verdict in {"ok", "clear"} and reason.startswith(_DAEMON_REASON_PREFIX):
        updated = replace(
            entry, last_status="ok", last_status_at=now, last_error_code=None,
            last_error_reason=None, last_error_message=None,
            last_error_reset_at=None)
    else:
        return
    payloads = [(updated if e.id == entry.id else e).to_dict() for e in entries]
    persist_pool_entries(slug, payloads)


class HealthDaemon:
    """Staggered checker for one profile home; injectable for tests."""

    def __init__(
        self, home: Any, *,
        targets: Optional[Callable[[], list[dict[str, Any]]]] = None,
        probe: Optional[Callable[[dict[str, Any]], Any]] = None,
        badge_writer: Optional[Callable[..., None]] = None,
    ):
        self.home = Path(home).expanduser().resolve()
        self._targets = targets or (lambda: enumerate_targets(self.home))
        self._probe = probe or (lambda target: _default_probe(self.home, target))
        self._badge = badge_writer or _pool_badge_writer(self.home)
        self._records: dict[str, dict[str, Any]] = self._load()
        self._task: Optional[asyncio.Task] = None

    # ── store ──────────────────────────────────────────────────────────
    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads((self.home / STORE_FILENAME).read_text(encoding="utf-8"))
            records = data.get("providers") if isinstance(data, dict) else None
            return {str(k): dict(v) for k, v in records.items()
                    if isinstance(v, dict)} if isinstance(records, dict) else {}
        except Exception:
            return {}

    def _save(self) -> None:
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.home, prefix=".health-daemon-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump({"providers": self._records}, handle, indent=1,
                              sort_keys=True)
                os.replace(tmp, self.home / STORE_FILENAME)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        except Exception:
            logger.debug("Health daemon store save failed", exc_info=True)

    def records(self) -> dict[str, dict[str, Any]]:
        return {slug: dict(record) for slug, record in self._records.items()}

    # ── checking ───────────────────────────────────────────────────────
    def run_once(self, *, now: Optional[float] = None) -> list[dict[str, Any]]:
        """Check every due provider once, sequentially (staggered due times)."""
        now = time.time() if now is None else now
        try:
            targets = self._targets()
        except Exception:
            logger.debug("Health daemon target enumeration failed", exc_info=True)
            return []
        step = min(STAGGER_STEP_SECONDS,
                   CHECK_INTERVAL_SECONDS / max(len(targets), 1))
        checked = []
        for index, target in enumerate(targets):
            slug = str(target.get("slug") or "")
            if not slug:
                continue
            record = self._records.get(slug)
            if record is None:
                record = self._records[slug] = {
                    "slug": slug, "name": str(target.get("name") or slug),
                    "custom": bool(target.get("custom")),
                    "credential_fingerprint": "",
                    "last_checked_at": None, "last_accessible_at": None,
                    "last_healthy_at": None, "issue_since": None,
                    "last_issue_at": None, "verdict": None,
                    "primary_status": None, "reason": "",
                    "dead_marked_at": None,
                    "next_check_at": now + index * step,
                    "checks": 0,
                }
            record["name"] = str(target.get("name") or slug)
            record["custom"] = bool(target.get("custom"))
            if self._credential_changed(record, target, now):
                pass  # reset already scheduled an immediate recheck below
            if float(record.get("next_check_at") or 0) > now:
                continue
            checked.append(self._check(target, record, now))
        # Providers no longer added/custom leave the store.
        live = {str(t.get("slug") or "") for t in targets}
        for slug in list(self._records):
            if slug not in live:
                self._records.pop(slug, None)
        self._save()
        return checked

    def _credential_changed(self, record: dict[str, Any],
                            target: dict[str, Any], now: float) -> bool:
        """Dead-mark reset when the credential behind a provider changes."""
        api_key = str(target.get("api_key") or "")
        material = str(target.get("credential_material") or api_key)
        if not material or not record.get("dead_marked_at"):
            return False
        fingerprint = _fingerprint(material)
        known = str(record.get("credential_fingerprint") or "")
        if not known or known == fingerprint:
            return False
        record["dead_marked_at"] = None
        record["credential_fingerprint"] = fingerprint
        record["next_check_at"] = now
        self._badge(record["slug"], api_key, "clear", None, now, now)
        return True

    def _check(self, target: dict[str, Any], record: dict[str, Any],
               now: float) -> dict[str, Any]:
        slug = record["slug"]
        try:
            result = self._probe(target)
        except Exception as exc:
            logger.debug("Health daemon probe failed for %s", slug, exc_info=True)
            result = None
            record["reason"] = f"Probe failed ({type(exc).__name__})."
        primary = None
        if result is not None:
            primary = next(
                (r for r in getattr(result, "endpoints", [])
                 if getattr(r.endpoint, "primary", False)), None)
            record["reason"] = str(getattr(result, "reason", "") or "")[:200]
        status = getattr(primary, "status", None) if primary is not None else None
        verdict = str(getattr(result, "verdict", "") or "review")
        api_key = str(getattr(getattr(result, "target", None), "api_key", "")
                      or target.get("api_key") or "")
        record.update({
            "last_checked_at": now, "primary_status": status,
            "verdict": verdict, "checks": int(record.get("checks") or 0) + 1,
        })
        material = str(target.get("credential_material") or api_key)
        if material:
            record["credential_fingerprint"] = _fingerprint(material)
        if status is not None:
            record["last_accessible_at"] = now
        if verdict == "ok":
            record["last_healthy_at"] = now
            record["issue_since"] = None
            record["dead_marked_at"] = None
            record["next_check_at"] = now + CHECK_INTERVAL_SECONDS
            self._badge(slug, api_key, "ok", status, now, record["next_check_at"])
        elif status in DEAD_STATUSES:
            if not record.get("issue_since"):
                record["issue_since"] = now
            record["last_issue_at"] = now
            record["dead_marked_at"] = record.get("dead_marked_at") or now
            record["next_check_at"] = now + DEAD_RECHECK_SECONDS
            self._badge(slug, api_key, "dead", status, now, record["next_check_at"])
        else:
            if not record.get("issue_since"):
                record["issue_since"] = now
            record["last_issue_at"] = now
            record["next_check_at"] = now + CHECK_INTERVAL_SECONDS
        return dict(record)

    # ── loop ───────────────────────────────────────────────────────────
    async def _loop(self) -> None:
        while daemon_enabled(self.home):
            try:
                await asyncio.to_thread(self.run_once)
            except Exception:
                logger.debug("Health daemon cycle failed", exc_info=True)
            await asyncio.sleep(LOOP_TICK_SECONDS)

    def start(self) -> bool:
        """Start the background loop when the beta is on; False otherwise."""
        if self._task is not None and not self._task.done():
            return True
        if not daemon_enabled(self.home):
            return False
        try:
            self._task = asyncio.get_running_loop().create_task(self._loop())
        except RuntimeError:
            return False
        return True

    def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()


_DAEMONS: dict[str, HealthDaemon] = {}


def ensure_daemon(home: Any) -> Optional[HealthDaemon]:
    """Start (or return) the daemon for a home when its beta is on."""
    key = str(Path(home).expanduser().resolve())
    daemon = _DAEMONS.get(key)
    if daemon is None:
        daemon = _DAEMONS[key] = HealthDaemon(key)
    return daemon if daemon.start() else None


def stop_daemon(home: Any) -> None:
    key = str(Path(home).expanduser().resolve())
    daemon = _DAEMONS.pop(key, None)
    if daemon is not None:
        daemon.stop()


def daemon_running(home: Any) -> bool:
    daemon = _DAEMONS.get(str(Path(home).expanduser().resolve()))
    return bool(daemon and daemon.running)
