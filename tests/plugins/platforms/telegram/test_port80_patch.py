"""Port-80 MTProto patch: opt-in by hooks dir, idempotent, 443->80 only."""
import sys
import types

from plugins.platforms.telegram import port80


def _fake_connection_module():
    mod = types.ModuleType(port80.TARGET)

    class Connection:
        def __init__(self, ip, port, dc_id, **kw):
            self.ip, self.port, self.dc_id = ip, port, dc_id

    mod.Connection = Connection
    return mod


def test_disabled_without_hooks_dir(tmp_path):
    assert port80.enabled(tmp_path) is False
    assert port80.install_if_enabled(tmp_path) is False


def test_enabled_with_hooks_dir(tmp_path):
    (tmp_path / "port80-hooks").mkdir()
    assert port80.enabled(tmp_path) is True


def test_patch_rewrites_443_only_and_is_idempotent():
    mod = _fake_connection_module()
    port80._patch(mod)
    port80._patch(mod)
    assert mod.Connection("1.2.3.4", 443, 2).port == 80
    assert mod.Connection("1.2.3.4", 80, 2).port == 80
    assert mod.Connection("1.2.3.4", 5222, 2).port == 5222


def test_install_patches_already_imported_module(tmp_path, monkeypatch):
    (tmp_path / "port80-hooks").mkdir()
    mod = _fake_connection_module()
    monkeypatch.setitem(sys.modules, port80.TARGET, mod)
    assert port80.install_if_enabled(tmp_path) is True
    assert mod.Connection("1.2.3.4", 443, 2).port == 80
