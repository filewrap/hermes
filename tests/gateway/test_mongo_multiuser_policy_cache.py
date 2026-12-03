"""The multiuser policy cache must not re-open ``.env`` on every turn.

``gateway.provider_sharing.acting_user_scope`` resolves the launch owner id on
the gateway event loop once per turn, through ``mongo_multiuser._profile_env``.
The old code re-read the launch ``.env`` on every call (the digest cache saved
the parse, not the read), so a busy gateway opened a profile file on its loop
on every turn — the exact stall the loop-IO audit forbids. The cache now keys
on the file's stat signature (mtime_ns + size) and skips the read when the file
is unchanged; the digest stays the backstop on any re-read.
"""

import sys
from pathlib import Path

from gateway import mongo_multiuser


def _count_env_opens(path: Path):
    """Count audit ``open`` events for *path* while the wrapped calls run."""
    target = str(path)
    seen: list[str] = []

    def hook(event, args):
        if event != "open" or not args:
            return
        candidate = args[0]
        if isinstance(candidate, str) and candidate == target:
            seen.append(candidate)

    return seen, hook


def test_profile_env_skips_read_when_unchanged(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env_path = home / ".env"
    env_path.write_text("OPENAI_API_KEY=sk-fake\nOWNER_TELEGRAM_ID=123\n", encoding="utf-8")

    seen, hook = _count_env_opens(env_path)
    sys.addaudithook(hook)
    try:
        first = mongo_multiuser._profile_env(home)
        assert first.get("OWNER_TELEGRAM_ID") == "123"
        assert mongo_multiuser.enabled(home) is True
        first_opens = len(seen)
        assert first_opens >= 1, "the first call must read the file"

        second = mongo_multiuser._profile_env(home)
        assert second == first
        assert mongo_multiuser.enabled(home) is True
        assert len(seen) == first_opens, "unchanged file must not be re-opened"
    finally:
        # Audit hooks cannot be removed; the hook only records the exact tmp path.
        pass


def test_profile_env_rereads_after_change(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env_path = home / ".env"
    env_path.write_text("OWNER_TELEGRAM_ID=123\n", encoding="utf-8")
    assert mongo_multiuser.owner_user_id(home) == "123"

    env_path.write_text("OWNER_TELEGRAM_ID=456\n", encoding="utf-8")
    assert mongo_multiuser.owner_user_id(home) == "456"
    assert mongo_multiuser._profile_env(home).get("OWNER_TELEGRAM_ID") == "456"


def test_profile_env_missing_file_is_empty(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    assert mongo_multiuser._profile_env(home) == {}
    assert mongo_multiuser.enabled(home) is False
