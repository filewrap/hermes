"""REA-Web bundled runner: owner-word gate, named script, named target.

The reverse-engineer-website skill (Atharvsinh-codez/REA-Web, MIT,
LICENSE beside the bundle) ships inside this plugin under rea_web/:
SKILL.md, references, and the capture/slice/snapshot/compare/probe
scripts with their package.json. Fully runnable on the host: node
>= 20 plus `npm ci` in rea_web/scripts (done once, on first gated
run, when node_modules is absent).

Bible rule enforced in code, not prompt: these are third-party
scripts; execution needs the owner's explicit word, then only the
named script for the named target. owner_asked must be true, the
script must be on the allowlist, and for target-taking scripts the
approved target URL must be the argument. The Context.dev key comes
from the host environment only (CONTEXT_DEV_API_KEY): --env-file is
stripped, the key is never an argument, and any echo of it in script
output is scrubbed before the result returns.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional, Sequence

from .engine import UinalogyError, validate_target

REA_SCRIPTS = ("capture", "slice", "snapshot", "compare", "probe")
# Scripts whose first argument is the approved target URL.
_TARGET_SCRIPTS = ("capture", "probe", "snapshot")
_KEY_ENV = "CONTEXT_DEV_API_KEY"


def bundled_rea_dir() -> Path:
    return Path(__file__).resolve().parent / "rea_web"


def _ensure_deps(root: Path) -> None:
    """npm ci once when node_modules is absent; honest failure."""
    scripts = root / "scripts"
    if (scripts / "node_modules").is_dir():
        return
    npm = shutil.which("npm")
    if not npm:
        raise UinalogyError(
            "REA-Web scripts need node >= 20 and npm on the host; "
            "npm not found, dependencies cannot install")
    done = subprocess.run(
        [npm, "ci", "--no-audit", "--no-fund"], cwd=scripts,
        capture_output=True, text=True, timeout=600)
    if done.returncode != 0:
        raise UinalogyError(
            "REA-Web dependency install (npm ci) failed: "
            + (done.stderr or done.stdout)[-500:])


def _scrub(text: str, key: Optional[str]) -> str:
    if key:
        text = text.replace(key, "<redacted>")
    return text


def run_rea_script(*, script: str, target: str,
                   args: Sequence[str] = (),
                   owner_asked: bool = False,
                   cwd: Optional[str] = None,
                   timeout: int = 900) -> dict[str, Any]:
    """Run one bundled REA-Web script under the owner-word gate."""
    if not owner_asked:
        raise UinalogyError(
            "REA-Web scripts are third-party code: execution needs "
            "the owner's explicit word for the named script and "
            "named target; owner_asked is false, nothing ran")
    if script not in REA_SCRIPTS:
        raise UinalogyError(
            f"unknown REA-Web script {script!r}; named scripts are "
            f"{REA_SCRIPTS}")
    checked = validate_target(target)
    clean: list[str] = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg == "--env-file":  # host env only, never key files
            skip_next = True
            continue
        if arg.startswith("--env-file="):
            continue
        clean.append(str(arg))
    if script in _TARGET_SCRIPTS:
        if not clean or clean[0] != checked["url"]:
            raise UinalogyError(
                f"{script} runs only for the named target "
                f"{checked['url']}; first argument must be that URL")
    try:
        from agent.secret_scope import get_secret
        key = (get_secret(_KEY_ENV) or "").strip() or None
    except Exception:
        key = os.environ.get(_KEY_ENV, "").strip() or None
    if script == "capture" and not key:
        raise UinalogyError(
            f"capture needs {_KEY_ENV} in the host environment; "
            "set it on the host, never paste it into chat or files")
    node = shutil.which("node")
    if not node:
        raise UinalogyError(
            "REA-Web scripts need node >= 20 on the host; "
            "node not found")
    root = bundled_rea_dir()
    script_path = root / "scripts" / f"{script}.mjs"
    if not script_path.is_file():
        raise UinalogyError(f"bundled REA-Web script missing: {script}")
    _ensure_deps(root)
    env = dict(os.environ)
    if key:
        env[_KEY_ENV] = key
    done = subprocess.run(
        [node, str(script_path), *clean], cwd=cwd or os.getcwd(),
        env=env, capture_output=True, text=True, timeout=timeout)
    return {
        "success": done.returncode == 0,
        "script": script,
        "target": checked["url"],
        "returncode": done.returncode,
        "stdout": _scrub(done.stdout, key),
        "stderr": _scrub(done.stderr, key),
    }
