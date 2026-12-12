"""Telegram dependency probe reports a missing Telethon install as unavailable."""
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[4]
_PROBE = """
import importlib.abc, sys
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "telethon" or name.startswith("telethon."):
            raise ModuleNotFoundError("No module named " + repr(name), name=name)
sys.meta_path.insert(0, Block())
sys.modules.pop("telethon", None)
from plugins.platforms.telegram.adapter import telegram_deps_present
print("AVAILABLE", telegram_deps_present())
"""


def test_missing_telethon_reports_unavailable():
    out = subprocess.run([sys.executable, "-c", _PROBE], cwd=_ROOT, capture_output=True,
                         text=True, timeout=120, stdin=subprocess.DEVNULL, check=False).stdout
    assert "AVAILABLE False" in out
