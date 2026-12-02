import json
from pathlib import Path
from bnet_switcher.core.session_manager import SessionManager, WinRegBackend


class FakeRegistryBackend:
    def __init__(self):
        self.values = {"UnifiedAuth": [{"name": "token", "type": 1, "data": "eA=="}], "Identity": []}

    def export_subkey(self, name):
        return list(self.values[name])

    def import_subkey(self, name, entries):
        self.values[name] = list(entries)

    def clear_subkey(self, name):
        self.values[name] = []


def test_reg_binary_encode_decode_roundtrip():
    original = b"\x00\x01\xff\x80"
    encoded = WinRegBackend.encode_value("AuthBlob", 3, original)
    assert encoded["encoding"] == "bytes"
    assert WinRegBackend.decode_value(encoded) == original


def build(tmp_path, registry=None):
    roaming = tmp_path / "roaming"
    local = tmp_path / "local"
    roaming.mkdir()
    (roaming / "Battle.net.config").write_text(json.dumps({"Client": {"SavedAccountNames": "old@x, TEST@x", "AutoLogin": "true"}, "Games": {"wow": 1}, "Other": 3}), encoding="utf-8")
    manager = SessionManager(roaming, local, tmp_path / "data", registry or FakeRegistryBackend())
    return manager


def test_config_reordering_preserves_other_keys(tmp_path):
    manager = build(tmp_path)
    manager.edit_battle_net_config("test@x", False)
    data = json.loads(manager.config_path.read_text(encoding="utf-8"))
    assert data["Client"] == {"SavedAccountNames": "test@x,old@x", "AutoLogin": "false"}
    assert data["Games"] == {"wow": 1}
    assert data["Other"] == 3
    assert (manager.data_dir / "initial_backup" / "Battle.net.config").exists()


def test_backup_once_and_restore(tmp_path):
    registry = FakeRegistryBackend()
    manager = build(tmp_path, registry)
    manager.ensure_initial_backup()
    original = manager.config_path.read_bytes()
    manager.edit_battle_net_config("new@x", True)
    registry.clear_subkey("UnifiedAuth")
    assert manager.restore_initial_backup()
    assert manager.config_path.read_bytes() == original
    assert registry.values["UnifiedAuth"]


def test_session_cache_snapshot_restore_clear(tmp_path):
    registry = FakeRegistryBackend()
    manager = build(tmp_path, registry)
    cache = manager.cache_path
    cache.mkdir(parents=True)
    (cache / "test.txt").write_text("cache")
    snap = manager.save_session_snapshot("abc", "user@x")
    assert json.loads((snap / "metadata.json").read_text())["email"] == "user@x"
    assert manager.has_snapshot("abc")
    (cache / "test.txt").write_text("changed")
    registry.clear_subkey("UnifiedAuth")
    assert manager.restore_session_snapshot("abc")
    assert (cache / "test.txt").read_text() == "cache"
    assert registry.values["UnifiedAuth"]
    manager.clear_live_auth_state()
    assert not cache.exists()
    assert not registry.values["UnifiedAuth"]
    manager.delete_session_snapshot("abc")
    assert not manager.has_snapshot("abc")
