"""Port-80 MTProto transport for hosts where outbound TCP 443 is hijacked.

Some hosts intercept outbound 443, which kills long-lived Telegram MTProto
connections. Telegram DCs also listen on port 80, so on those hosts every
MTProto connection is rewritten 443 -> 80.

Opt-in signal: a ``port80-hooks`` directory in the Hermes home. That
directory is the operator's record that this host needs port-80 mode
(it previously held hand-copied .pth/sitecustomize hooks that had to be
re-copied into every new venv generation). Normal installs have no such
directory and are untouched. Applying the patch in-process at plugin
registration means a new env generation needs no manual hook copy.
"""
from __future__ import annotations

import importlib.abc
import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TARGET = "telethon.network.connection.connection"
_PORT_MAP = {443: 80}
_HOOKS_DIR = "port80-hooks"


def enabled(home: Path | None = None) -> bool:
    """True when the operator opted this host into port-80 mode."""
    if home is None:
        try:
            from hermes_constants import get_hermes_home
            home = get_hermes_home()
        except Exception:  # health: allow BLE001 -- probe must not raise
            return False
    try:
        return (Path(home) / _HOOKS_DIR).is_dir()
    except OSError:
        return False


def _patch(module: Any) -> None:
    try:
        cls = module.Connection
        if getattr(cls, "_port80_patched", False):
            return
        orig_init = cls.__init__

        def __init__(self, ip, port, dc_id, **kw):
            orig_init(self, ip, _PORT_MAP.get(port, port), dc_id, **kw)

        cls.__init__ = __init__
        cls._port80_patched = True
    except Exception:  # health: allow BLE001 -- patch is best-effort
        logger.debug("port80 patch failed", exc_info=True)


class _Finder(importlib.abc.MetaPathFinder):
    """Patch the Telethon connection module right after it loads."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname != TARGET:
            return None
        spec = None
        for finder in sys.meta_path:
            if finder is self:
                continue
            try:
                spec = finder.find_spec(fullname, path, target)
            except Exception:  # health: allow BLE001 -- finder chain probe
                spec = None
            if spec is not None:
                break
        if spec is None or spec.loader is None:
            return None
        orig_loader = spec.loader

        class _Loader(importlib.abc.Loader):
            def create_module(self, s):
                return orig_loader.create_module(s)

            def exec_module(self, m):
                orig_loader.exec_module(m)
                _patch(m)

        spec.loader = _Loader()
        return spec


def install_if_enabled(home: Path | None = None) -> bool:
    """Install the 443->80 rewrite when this host opted in. Idempotent."""
    if not enabled(home):
        return False
    if not any(isinstance(f, _Finder) for f in sys.meta_path):
        sys.meta_path.insert(0, _Finder())
    module = sys.modules.get(TARGET)
    if module is not None:
        _patch(module)
    logger.info("Telegram port-80 MTProto mode enabled (port80-hooks present)")
    return True
