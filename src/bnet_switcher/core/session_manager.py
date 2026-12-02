import base64
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from .bnet_paths import local_bnet_dir, roaming_bnet_dir
from .crypto import protect_bytes, unprotect_bytes


class RegistryBackend(Protocol):
    def export_subkey(self, subkey_name: str) -> list[dict]: ...
    def import_subkey(self, subkey_name: str, entries: list[dict]) -> None: ...
    def clear_subkey(self, subkey_name: str) -> None: ...


class WinRegBackend:
    ROOT = r"Software\Blizzard Entertainment\Battle.net"

    def _winreg(self):
        import winreg
        return winreg

    @staticmethod
    def encode_value(name, kind, value):
        if isinstance(value, bytes):
            return {"name": name, "type": kind, "encoding": "bytes", "data": base64.b64encode(value).decode("ascii")}
        return {"name": name, "type": kind, "encoding": "json", "data": value}

    @staticmethod
    def decode_value(entry):
        if entry.get("encoding") == "bytes":
            return base64.b64decode(entry["data"])
        if entry.get("encoding") == "json":
            return entry["data"]
        return json.loads(base64.b64decode(entry["data"]).decode("utf-8"))

    def export_subkey(self, subkey_name: str) -> list[dict]:
        if subkey_name not in {"UnifiedAuth", "Identity"}:
            raise ValueError("Unsupported Battle.net registry subkey")
        winreg = self._winreg()
        path = self.ROOT + "\\" + subkey_name
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ)
        except FileNotFoundError:
            return []
        entries = []
        with key:
            index = 0
            while True:
                try:
                    name, value, kind = winreg.EnumValue(key, index)
                except OSError:
                    break
                index += 1
                entries.append(self.encode_value(name, kind, value))
        return entries

    def import_subkey(self, subkey_name: str, entries: list[dict]) -> None:
        if subkey_name not in {"UnifiedAuth", "Identity"}:
            raise ValueError("Unsupported Battle.net registry subkey")
        winreg = self._winreg()
        path = self.ROOT + "\\" + subkey_name
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as key:
            for entry in entries:
                value = self.decode_value(entry)
                winreg.SetValueEx(key, entry["name"], 0, entry["type"], value)

    def clear_subkey(self, subkey_name: str) -> None:
        if subkey_name not in {"UnifiedAuth", "Identity"}:
            raise ValueError("Unsupported Battle.net registry subkey")
        winreg = self._winreg()
        path = self.ROOT + "\\" + subkey_name
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE)
        except FileNotFoundError:
            return
        with key:
            while winreg.QueryInfoKey(key)[1]:
                name = winreg.EnumValue(key, 0)[0]
                winreg.DeleteValue(key, name)


class SessionManager:
    SUBKEYS = ("UnifiedAuth", "Identity")

    def __init__(self, roaming_root=None, local_root=None, data_dir=None, registry_backend=None):
        self.roaming_root = Path(roaming_root or roaming_bnet_dir())
        self.local_root = Path(local_root or local_bnet_dir())
        self.data_dir = Path(data_dir or (Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "BattleNetSwitcher"))
        self.registry = registry_backend or WinRegBackend()

    @property
    def config_path(self):
        return self.roaming_root / "Battle.net.config"

    @property
    def cache_path(self):
        return self.local_root / "BrowserCaches" / "common"

    def _registry_dump(self):
        return {name: self.registry.export_subkey(name) for name in self.SUBKEYS}

    def _write_registry_dump(self, path):
        raw = json.dumps(self._registry_dump(), ensure_ascii=False).encode("utf-8")
        path.write_bytes(protect_bytes(raw))

    def ensure_initial_backup(self) -> Path:
        backup = self.data_dir / "initial_backup"
        marker = backup / "registry.bin"
        if marker.exists():
            return backup
        backup.mkdir(parents=True, exist_ok=True)
        if self.config_path.is_file():
            shutil.copy2(self.config_path, backup / "Battle.net.config")
        self._write_registry_dump(marker)
        return backup

    def restore_initial_backup(self) -> bool:
        backup = self.data_dir / "initial_backup"
        marker = backup / "registry.bin"
        if not marker.is_file():
            return False
        config = backup / "Battle.net.config"
        if config.is_file():
            self.roaming_root.mkdir(parents=True, exist_ok=True)
            self._atomic_bytes(self.config_path, config.read_bytes())
        self._restore_registry_dump(marker)
        return True

    @staticmethod
    def _atomic_bytes(path: Path, content: bytes):
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_bytes(content)
        os.replace(temp, path)

    def edit_battle_net_config(self, email: str, auto_login: bool) -> None:
        self.ensure_initial_backup()
        data = json.loads(self.config_path.read_text(encoding="utf-8")) if self.config_path.exists() else {}
        client = data.setdefault("Client", {})
        current = client.get("SavedAccountNames", "")
        names = [part.strip() for part in current.split(",") if part.strip()]
        names = [email] + [name for name in names if name.casefold() != email.casefold()]
        client["SavedAccountNames"] = ",".join(names)
        client["AutoLogin"] = "true" if auto_login else "false"
        content = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        self._atomic_bytes(self.config_path, content)

    def save_session_snapshot(self, account_id: str, email: str) -> Path:
        path = self.data_dir / "sessions" / account_id
        path.mkdir(parents=True, exist_ok=True)
        self._write_registry_dump(path / "registry.bin")
        cache = path / "common"
        if cache.exists():
            shutil.rmtree(cache)
        if self.cache_path.is_dir():
            shutil.copytree(self.cache_path, cache)
        metadata = {"email": email, "updated_at": datetime.now(timezone.utc).isoformat()}
        (path / "metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        return path

    def _restore_registry_dump(self, path):
        dump = json.loads(unprotect_bytes(path.read_bytes()).decode("utf-8"))
        for subkey in self.SUBKEYS:
            self.registry.clear_subkey(subkey)
            self.registry.import_subkey(subkey, dump.get(subkey, []))

    def restore_session_snapshot(self, account_id: str) -> bool:
        path = self.data_dir / "sessions" / account_id
        registry_path = path / "registry.bin"
        if not registry_path.is_file():
            return False
        self._restore_registry_dump(registry_path)
        snapshot_cache = path / "common"
        if snapshot_cache.is_dir():
            if self.cache_path.exists():
                shutil.rmtree(self.cache_path)
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(snapshot_cache, self.cache_path)
        return True

    def has_snapshot(self, account_id: str) -> bool:
        return (self.data_dir / "sessions" / account_id / "registry.bin").is_file()

    def delete_session_snapshot(self, account_id: str) -> None:
        path = self.data_dir / "sessions" / account_id
        if path.exists():
            shutil.rmtree(path)

    def clear_live_auth_state(self) -> None:
        self.ensure_initial_backup()
        for subkey in self.SUBKEYS:
            self.registry.clear_subkey(subkey)
        if self.cache_path.exists():
            shutil.rmtree(self.cache_path)
