"""Automatic one-pass provisioning and doctor for Vault.

One provision run repairs every code-owned wiring piece: system users,
store initialization as the Vault user, sidecar config, systemd unit and
service start, canonical gateway env, gateway profile ``.env``, and the
``hermes_vault`` plugin enable. Stale origin/owner/bot values are replaced;
operator programs/consumers and unrelated profile env lines are preserved.

Limits, plainly: code cannot create the owner's BotFather Mini App, cannot
create DNS/TLS for a domain the owner does not control, and cannot make a
single-UID host isolated. Behind a TLS-terminating proxy (Instabox) the
sidecar listens plain HTTP on loopback only and the canonical external
origin remains HTTPS. Doctor names every remaining requirement.
"""

import json
import os
import pwd
import shutil
import subprocess
import tempfile
from pathlib import Path

from .broker import fixed_https
from .client import KEYS as GATEWAY_ENV_KEYS
from .store import fail, initialize


PLUGIN_NAME = "hermes_vault"


def _uid(user):
    try:
        return pwd.getpwnam(user).pw_uid
    except (KeyError, TypeError):
        return -1


def _gid(user):
    try:
        return pwd.getpwnam(user).pw_gid
    except (KeyError, TypeError):
        return -1


def _infer_hermes_home(gateway_user):
    if os.environ.get("HERMES_HOME"):
        return os.environ["HERMES_HOME"]
    try:
        return str(Path(pwd.getpwnam(gateway_user).pw_dir) / ".hermes")
    except (KeyError, TypeError):
        return None


def provision_plan(*, origin, owner_id, bot_id, gateway_user="hermes",
                   vault_user="hermes-vault", exec_user="hermes-vault-exec",
                   base="/", python="/usr/bin/python3", repo="/opt/hermes",
                   app_name="vault", hermes_home=None,
                   behind_tls_proxy=False, listen_host=None,
                   listen_port=None, gateway_service=None,
                   restart_gateway=True):
    origin = fixed_https(origin, origin_only=True)
    for v in (owner_id, bot_id):
        if not str(v).isdigit() or int(v) <= 0:
            fail()
    if behind_tls_proxy:
        listen_host = listen_host or "127.0.0.1"
        listen_port = int(listen_port or 9120)
        if listen_host not in {"127.0.0.1", "::1", "localhost"}:
            fail()
    else:
        listen_host = listen_host or "0.0.0.0"
        listen_port = int(listen_port or 443)
    hermes_home = hermes_home or _infer_hermes_home(gateway_user)
    root = Path(base)
    data = root / "var/lib/hermes-vault"
    run = root / "run/hermes-vault"
    etc = root / "etc/hermes-vault"
    config = {
        "origin": origin,
        "listen_host": listen_host, "listen_port": listen_port,
        "behind_tls_proxy": bool(behind_tls_proxy),
        "data_dir": str(data),
        "socket": str(run / "control.sock"),
        "gateway_user": gateway_user, "vault_user": vault_user,
        "app_name": app_name,
        "gateway_uid": _uid(gateway_user), "gateway_gid": _gid(gateway_user),
        "telegram_owner_id": str(owner_id), "telegram_bot_id": str(bot_id),
        "server_cert": str(etc / "server-chain.pem"),
        "server_key": str(etc / "server.key"),
        "isolated_gateway_confirmed": gateway_user != vault_user,
        "exec_user": exec_user,
        "consumers": {}, "programs": {},
    }
    unit = f"""[Unit]
Description=Hermes Vault sidecar (separate identity; agent never reads values)
After=network-online.target
Wants=network-online.target

[Service]
User={vault_user}
Group={vault_user}
WorkingDirectory={repo}
Environment=PYTHONPATH={repo}
ExecStart={python} -m plugins.hermes_vault.service serve {etc}/config.json
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths={data}
RuntimeDirectory=hermes-vault
RuntimeDirectoryMode=0750
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
UMask=0077

[Install]
WantedBy=multi-user.target
"""
    gateway_env = {
        "HERMES_VAULT_SOCKET": str(run / "control.sock"),
        "HERMES_VAULT_ORIGIN": origin,
        "HERMES_VAULT_APP_NAME": app_name,
        "HERMES_VAULT_OWNER_ID": str(owner_id),
        "HERMES_VAULT_BOT_ID": str(bot_id),
        "HERMES_VAULT_PROFILE_HOME": str(hermes_home or ""),
    }
    return {"config": config, "config_path": str(etc / "config.json"),
            "data_dir": str(data), "run_dir": str(run), "etc_dir": str(etc),
            "base": str(base), "repo": repo, "python": python,
            "units": {"hermes-vault.service": unit},
            "unit_dir": str(root / "etc/systemd/system"),
            "gateway_env": gateway_env,
            "gateway_env_path": str(etc / "gateway.env"),
            "gateway_user": gateway_user, "vault_user": vault_user,
            "exec_user": exec_user,
            "origin": origin, "app_name": app_name,
            "behind_tls_proxy": bool(behind_tls_proxy),
            "listen_host": listen_host, "listen_port": listen_port,
            "gateway_service": gateway_service,
            "restart_gateway": bool(restart_gateway),
            "hermes_home": str(hermes_home) if hermes_home else None}


def _plugin_lists(hermes_home):
    if not hermes_home:
        return None, None
    try:
        from hermes_cli.config import read_user_config_raw

        config = read_user_config_raw(Path(hermes_home) / "config.yaml")
    except Exception:
        return None, None
    plugins = config.get("plugins") if isinstance(config, dict) else None
    if not isinstance(plugins, dict):
        return [], []
    enabled = plugins.get("enabled")
    disabled = plugins.get("disabled")
    return (list(enabled) if isinstance(enabled, list) else [],
            list(disabled) if isinstance(disabled, list) else [])


def plugin_enabled(hermes_home):
    enabled, disabled = _plugin_lists(hermes_home)
    if enabled is None:
        return False
    return PLUGIN_NAME in enabled and PLUGIN_NAME not in disabled


def _enable_plugin(hermes_home):
    """Enable hermes_vault; an explicit provision run is the owner's order,
    so a stale disabled entry is removed instead of left as a manual gap."""
    if not hermes_home:
        return "plugin NOT enabled: gateway profile home could not be inferred"
    enabled, disabled = _plugin_lists(hermes_home)
    if enabled is None:
        return f"plugin NOT enabled: cannot read {hermes_home}/config.yaml"
    if PLUGIN_NAME in enabled and PLUGIN_NAME not in disabled:
        return "plugin already enabled in gateway profile config"
    from hermes_cli.config import (
        atomic_config_write, require_readable_config_before_write)

    path = Path(hermes_home) / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    cfg = require_readable_config_before_write(path)
    plugins = cfg.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}
        cfg["plugins"] = plugins
    current = plugins.get("enabled")
    enabled = list(current) if isinstance(current, list) else []
    if PLUGIN_NAME not in enabled:
        enabled.append(PLUGIN_NAME)
    plugins["enabled"] = enabled
    current_disabled = plugins.get("disabled")
    if isinstance(current_disabled, list):
        plugins["disabled"] = [x for x in current_disabled if x != PLUGIN_NAME]
    atomic_config_write(path, cfg)
    return "plugin enabled in gateway profile config"


def _atomic_write(path, text, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _chown(path, user, group=None):
    if os.geteuid() != 0:
        return
    uid, gid = _uid(user), _gid(group or user)
    if uid >= 0 and gid >= 0:
        os.chown(path, uid, gid)


def _ensure_user(user):
    if _uid(user) > 0:
        return f"user {user} exists"
    useradd = shutil.which("useradd")
    if os.geteuid() != 0 or not useradd:
        return f"user {user} NOT created: provision must run as root"
    result = subprocess.run(
        [useradd, "--system", "--no-create-home",
         "--shell", "/usr/sbin/nologin", user],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False)
    if result.returncode != 0 or _uid(user) <= 0:
        return f"user {user} NOT created: useradd failed"
    return f"user {user} created"


def _merge_profile_env(plan):
    home = plan.get("hermes_home")
    if not home:
        return "gateway profile env NOT written: profile home unknown"
    path = Path(home) / ".env"
    kept = []
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            stripped = line.strip()
            key = stripped.split("=", 1)[0].strip() if "=" in stripped else ""
            if key not in GATEWAY_ENV_KEYS:
                kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    lines = kept + [f"{k}={plan['gateway_env'][k]}" for k in GATEWAY_ENV_KEYS]
    _atomic_write(path, "\n".join(lines) + "\n", 0o600)
    _chown(path, plan["gateway_user"])
    return "gateway profile env written with exact Vault wiring"


def _initialize_store(plan, manage_system):
    data = Path(plan["data_dir"])
    data.mkdir(parents=True, exist_ok=True)
    if (data / "master.key").exists():
        if os.geteuid() == 0:
            for child in [data, *data.iterdir()]:
                _chown(child, plan["vault_user"])
            data.chmod(0o700)
        return "store already initialized"
    if os.geteuid() == _uid(plan["vault_user"]) and os.geteuid() > 0:
        data.chmod(0o700)
        initialize(str(data))
        return "store initialized as vault user"
    runuser = shutil.which("runuser")
    if manage_system and os.geteuid() == 0 and runuser and _uid(plan["vault_user"]) > 0:
        _chown(data, plan["vault_user"])
        data.chmod(0o700)
        env = dict(os.environ, PYTHONPATH=plan["repo"])
        result = subprocess.run(
            [runuser, "-u", plan["vault_user"], "--", plan["python"], "-m",
             "plugins.hermes_vault.service", "init", str(data)],
            cwd=plan["repo"], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, check=False)
        if result.returncode == 0 and (data / "master.key").exists():
            return "store initialized as vault user"
        return "store NOT initialized: init as vault user failed"
    return "store NOT initialized: provision must run as root or vault user"


def _manage_services(plan):
    systemctl = shutil.which("systemctl")
    if not systemctl or os.geteuid() != 0 or plan["base"] != "/":
        return ["systemd service NOT started: provision must run as root on host"]
    done = []
    for argv, label in (
            ([systemctl, "daemon-reload"], "systemd daemon reloaded"),
            ([systemctl, "enable", "hermes-vault.service"], "vault service enabled"),
            ([systemctl, "restart", "hermes-vault.service"], "vault service restarted")):
        result = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60, check=False)
        done.append(label if result.returncode == 0 else label + " FAILED")
    if plan.get("restart_gateway"):
        service = plan.get("gateway_service")
        if not service:
            probe = subprocess.run(
                [systemctl, "cat", "hermes-gateway.service"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False)
            service = "hermes-gateway.service" if probe.returncode == 0 else None
        if service:
            result = subprocess.run(
                [systemctl, "restart", service],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, check=False)
            done.append("gateway restarted" if result.returncode == 0
                        else "gateway restart FAILED")
        else:
            done.append("gateway service not found; gateway restart not run")
    return done


def apply_plan(plan, *, write_units_to=None, manage_system=True):
    """Repair/write everything code can write in one idempotent pass."""
    done = []
    real_host = plan["base"] == "/"
    if manage_system and real_host:
        for user in (plan["vault_user"], plan["exec_user"]):
            if user:
                done.append(_ensure_user(user))
    # Users may have just been created; refresh resolved identities.
    plan["config"]["gateway_uid"] = _uid(plan["gateway_user"])
    plan["config"]["gateway_gid"] = _gid(plan["gateway_user"])
    plan["config"]["isolated_gateway_confirmed"] = (
        plan["gateway_user"] != plan["vault_user"]
        and _uid(plan["gateway_user"]) > 0
        and _uid(plan["vault_user"]) > 0
        and _uid(plan["gateway_user"]) != _uid(plan["vault_user"]))

    etc = Path(plan["etc_dir"])
    etc.mkdir(parents=True, exist_ok=True)
    cfg_path = Path(plan["config_path"])
    existing = {}
    if cfg_path.exists():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}
    merged = dict(existing)
    merged.update(plan["config"])
    for key in ("consumers", "programs"):
        if isinstance(existing.get(key), dict) and existing[key]:
            merged[key] = existing[key]
    for key in ("allow_private_hosts", "allow_same_uid_exec"):
        if key in existing:
            merged[key] = existing[key]
    _atomic_write(cfg_path, json.dumps(merged, indent=2) + "\n", 0o640)
    _chown(cfg_path, "root", plan["vault_user"])
    done.append("config written with exact origin/owner/bot")

    done.append(_initialize_store(plan, manage_system and real_host))
    run = Path(plan["run_dir"])
    run.mkdir(parents=True, exist_ok=True)
    if os.geteuid() == 0:
        _chown(run, plan["vault_user"], plan["gateway_user"])
        run.chmod(0o750)

    unit_dir = Path(write_units_to or plan["unit_dir"])
    for name, text in plan["units"].items():
        _atomic_write(unit_dir / name, text, 0o644)
    done.append("systemd unit written")

    env_path = Path(plan["gateway_env_path"])
    _atomic_write(env_path, "".join(
        f"{k}={plan['gateway_env'][k]}\n" for k in GATEWAY_ENV_KEYS), 0o640)
    _chown(env_path, "root", plan["gateway_user"])
    done.append("gateway env written with exact Vault wiring")
    done.append(_merge_profile_env(plan))
    done.append(_enable_plugin(plan.get("hermes_home")))
    if manage_system and real_host:
        done.extend(_manage_services(plan))
    return done


def _read_env_exact(path, expected):
    try:
        values = {}
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        return False
    return all(values.get(k) == expected[k] for k in GATEWAY_ENV_KEYS)


def doctor(plan, env=None):
    """Every requirement, pass/fail, named. No silent fail-closed."""
    env = os.environ if env is None else env
    cfg = plan["config"]
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    add("distinct_users",
        _uid(plan["gateway_user"]) > 0 and _uid(plan["vault_user"]) > 0
        and _uid(plan["gateway_user"]) != _uid(plan["vault_user"]),
        "gateway and vault must be different resolved OS users")
    add("vault_user_exists", _uid(plan["vault_user"]) > 0,
        f"provision creates {plan['vault_user']} when run as root")
    add("exec_user_exists", not plan.get("exec_user") or _uid(plan["exec_user"]) > 0,
        f"provision creates {plan.get('exec_user')} when run as root")
    add("gateway_user_exists", _uid(plan["gateway_user"]) > 0,
        f"gateway user {plan['gateway_user']}")
    add("config_written", Path(plan["config_path"]).exists(), plan["config_path"])
    config_ok = False
    try:
        written = json.loads(Path(plan["config_path"]).read_text(encoding="utf-8-sig"))
        config_ok = all(written.get(k) == cfg[k] for k in (
            "origin", "listen_host", "listen_port", "behind_tls_proxy",
            "data_dir", "socket", "telegram_owner_id", "telegram_bot_id",
            "exec_user"))
    except (OSError, ValueError, KeyError):
        config_ok = False
    add("config_values", config_ok,
        "sidecar config exact origin/owner/bot/socket/listen/exec user")
    add("store_initialized", (Path(plan["data_dir"]) / "master.key").exists(),
        "provision initializes the store as the vault user")
    if plan.get("behind_tls_proxy"):
        add("tls_proxy_loopback",
            plan["listen_host"] in {"127.0.0.1", "::1", "localhost"},
            "plain HTTP sidecar loopback only; external origin HTTPS via proxy")
    else:
        add("tls_cert", Path(cfg["server_cert"]).exists(),
            "TLS chain for " + plan["origin"] + " (owner domain step)")
        add("tls_key", Path(cfg["server_key"]).exists(), cfg["server_key"])
    add("socket_live", Path(cfg["socket"]).exists(),
        "sidecar running on control socket")
    add("gateway_env_file",
        _read_env_exact(plan["gateway_env_path"], plan["gateway_env"]),
        plan["gateway_env_path"] + " exact socket/origin/app/owner/bot/profile")
    profile_env = Path(plan["hermes_home"]) / ".env" if plan.get("hermes_home") else None
    add("gateway_profile_env",
        bool(profile_env) and _read_env_exact(profile_env, plan["gateway_env"]),
        "gateway profile .env exact Vault wiring; no manual env step")
    add("unit_written",
        (Path(plan["unit_dir"]) / "hermes-vault.service").exists(),
        "systemd unit written by provision")
    if plan["base"] == "/":
        systemctl = shutil.which("systemctl")
        active = False
        if systemctl:
            result = subprocess.run(
                [systemctl, "is-active", "--quiet", "hermes-vault.service"],
                capture_output=True, timeout=30, check=False)
            active = result.returncode == 0
        add("service_active", active, "hermes-vault.service active")
    add("plugin_enabled", plugin_enabled(plan.get("hermes_home")),
        "hermes_vault in plugins.enabled and not disabled in gateway profile")
    add("botfather_mini_app", bool(env.get("HERMES_VAULT_BOTFATHER_DONE")),
        "owner step, code cannot verify: BotFather Mini App '"
        + plan["app_name"] + "' -> " + plan["origin"] + "/mini-app")
    return checks


def existing_values(base="/", hermes_home=None):
    """Derive doctor inputs from provisioned files; no repeated manual flags."""
    root = Path(base)
    values = {}
    try:
        cfg = json.loads((root / "etc/hermes-vault/config.json").read_text(
            encoding="utf-8"))
        values.update({
            "origin": cfg.get("origin"), "owner_id": cfg.get("telegram_owner_id"),
            "bot_id": cfg.get("telegram_bot_id"),
            "behind_tls_proxy": bool(cfg.get("behind_tls_proxy")),
            "listen_host": cfg.get("listen_host"),
            "listen_port": cfg.get("listen_port"),
            "exec_user": cfg.get("exec_user"),
            "gateway_user": cfg.get("gateway_user"),
            "vault_user": cfg.get("vault_user"),
            "app_name": cfg.get("app_name"),
            "gateway_uid": cfg.get("gateway_uid"),
        })
    except (OSError, ValueError):
        pass
    env_path = root / "etc/hermes-vault/gateway.env"
    try:
        for line in env_path.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    except OSError:
        pass
    values.setdefault("origin", values.get("HERMES_VAULT_ORIGIN"))
    values.setdefault("owner_id", values.get("HERMES_VAULT_OWNER_ID"))
    values.setdefault("bot_id", values.get("HERMES_VAULT_BOT_ID"))
    values["hermes_home"] = hermes_home or values.get("HERMES_VAULT_PROFILE_HOME")
    return values
