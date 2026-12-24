"""The launch-home provider union must not re-open ``config.yaml`` per resolution.

``_union_global_provider_config`` runs on the gateway event loop per named-custom
resolution, and the uncached read opened the launch ``config.yaml`` there every
time (the loop-IO audit forbids profile-file opens on the loop). The union now
caches the global store keyed on the file's signature; a changed file re-reads.
"""

import sys
from pathlib import Path

from hermes_cli.runtime_provider_custom import _union_global_provider_config


def _count_opens(path: Path):
    target = str(path)
    seen: list[str] = []

    def hook(event, args):
        if event != "open" or not args:
            return
        candidate = args[0]
        if isinstance(candidate, str) and candidate == target:
            seen.append(candidate)

    return seen, hook


def test_union_skips_read_when_global_store_unchanged(tmp_path, monkeypatch):
    launch = tmp_path / ".hermes"
    profile = launch / "profiles" / "b2"
    profile.mkdir(parents=True)
    config_path = launch / "config.yaml"
    config_path.write_text(
        "providers:\n  gprov:\n    base_url: https://example.invalid/v1\n    api_key: k\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HERMES_HOME", str(profile))

    seen, hook = _count_opens(config_path)
    sys.addaudithook(hook)
    try:
        first = _union_global_provider_config({"model": {"default": "x"}})
        assert first["providers"]["gprov"]["base_url"] == "https://example.invalid/v1"
        first_opens = len(seen)
        assert first_opens >= 1, "the first union must read the global store"

        second = _union_global_provider_config({"model": {"default": "x"}})
        assert second["providers"]["gprov"]["base_url"] == "https://example.invalid/v1"
        assert len(seen) == first_opens, "unchanged global store must not be re-opened"
    finally:
        pass  # audit hooks cannot be removed; this one only records the tmp path


def test_union_rereads_after_global_store_change(tmp_path, monkeypatch):
    launch = tmp_path / ".hermes"
    profile = launch / "profiles" / "b2"
    profile.mkdir(parents=True)
    config_path = launch / "config.yaml"
    # Different lengths on rewrite so the file signature (size) must change.
    config_path.write_text(
        "providers:\n  gprov:\n    base_url: https://a.invalid/v1\n", encoding="utf-8"
    )
    monkeypatch.setenv("HERMES_HOME", str(profile))

    first = _union_global_provider_config({"model": {"default": "x"}})
    assert first["providers"]["gprov"]["base_url"] == "https://a.invalid/v1"

    config_path.write_text(
        "providers:\n  gprov-longer-name:\n    base_url: https://b.invalid/v1\n",
        encoding="utf-8",
    )
    second = _union_global_provider_config({"model": {"default": "x"}})
    assert "gprov-longer-name" in second["providers"]
    assert second["providers"]["gprov-longer-name"]["base_url"] == "https://b.invalid/v1"
