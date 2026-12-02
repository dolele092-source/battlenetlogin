import json
import os
from threading import RLock
from dataclasses import asdict, fields, replace
from pathlib import Path
from datetime import datetime, timezone

from .crypto import protect_str, unprotect_str
from .models import Account, AppSettings


def default_data_dir():
    return Path(os.environ.get("BNET_SWITCHER_DATA_DIR", Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "BattleNetSwitcher"))


class AccountStore:
    def __init__(self, root=None):
        self.root = Path(root or default_data_dir())
        self.root.mkdir(parents=True, exist_ok=True)
        self.accounts_path = self.root / "accounts.json"
        self.settings_path = self.root / "settings.json"
        self._io_lock = RLock()

    def _read(self, path, fallback):
        with self._io_lock:
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else fallback

    def _write(self, path, value):
        with self._io_lock:
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)

    def list_accounts(self):
        return [Account(**item) for item in self._read(self.accounts_path, [])]

    def get_account(self, account_id):
        return next((a for a in self.list_accounts() if a.id == account_id), None)

    def add_account(self, account):
        with self._io_lock:
            items = self.list_accounts()
            email = account.email.casefold()
            matches = [(index, existing) for index, existing in enumerate(items)
                       if existing.email.casefold() == email]
            if matches:
                if not account.encrypted_password or any(existing.encrypted_password for _, existing in matches):
                    raise ValueError("이미 등록된 이메일입니다")
                index, existing = matches[0]
                account = replace(
                    existing, email=account.email, nickname=account.nickname, battletag=account.battletag,
                    encrypted_password=account.encrypted_password, tags=account.tags, memo=account.memo,
                    favorite=account.favorite, excluded=account.excluded,
                )
                items[index] = account
            else:
                items.append(account)
            self.save_all(items)
        return account

    def update_account(self, account):
        items = self.list_accounts()
        if not any(a.id == account.id for a in items):
            raise KeyError(account.id)
        if any(a.id != account.id and a.email.casefold() == account.email.casefold() for a in items):
            raise ValueError("이미 등록된 이메일입니다")
        self._write(self.accounts_path, [account.to_dict() if a.id == account.id else a.to_dict() for a in items])
        return account

    def delete_account(self, account_id):
        items = self.list_accounts()
        remaining = [a for a in items if a.id != account_id]
        self._write(self.accounts_path, [a.to_dict() for a in remaining])
        return len(items) != len(remaining)

    @staticmethod
    def encrypt_password(password: str | None) -> str | None:
        return protect_str(password).hex() if password else None

    def set_password(self, account, password):
        account.encrypted_password = self.encrypt_password(password)
        if self.get_account(account.id):
            return self.update_account(account)
        return account

    def get_password(self, account):
        return unprotect_str(bytes.fromhex(account.encrypted_password)) if account.encrypted_password else None

    def set_battletag(self, account_id: str, battletag: str) -> Account | None:
        account = self.get_account(account_id)
        if account is None:
            return None
        account.battletag = battletag
        return self.update_account(account)

    def set_excluded(self, account_id: str, excluded: bool) -> Account | None:
        account = self.get_account(account_id)
        if account is None:
            return None
        account.excluded = excluded
        return self.update_account(account)

    def mark_login(self, account_id):
        account = self.get_account(account_id)
        if account:
            account.last_login_at = datetime.now(timezone.utc).isoformat()
            self.update_account(account)

    def mark_session_saved(self, account_id):
        account = self.get_account(account_id)
        if account:
            account.has_session = True
            account.session_updated_at = datetime.now(timezone.utc).isoformat()
            self.update_account(account)

    def load_settings(self):
        data = self._read(self.settings_path, {})
        if not isinstance(data, dict):
            return AppSettings()
        return AppSettings(**{field.name: data[field.name] for field in fields(AppSettings) if field.name in data})

    def save_settings(self, settings):
        self._write(self.settings_path, asdict(settings))

    def set_spreadsheet_password(self, settings: AppSettings, password: str | None) -> None:
        settings.spreadsheet_encrypted_password = self.encrypt_password(password)

    def get_spreadsheet_password(self, settings: AppSettings) -> str | None:
        encrypted = settings.spreadsheet_encrypted_password
        return unprotect_str(bytes.fromhex(encrypted)) if encrypted else None

    def import_saved_emails(self, config_path=None):
        p = Path(config_path or (Path(os.environ.get("APPDATA", "")) / "Battle.net" / "Battle.net.config"))
        if not p.is_file():
            return []
        data = json.loads(p.read_text(encoding="utf-8"))
        saved = data.get("Client", {}).get("SavedAccountNames", "")
        emails = [x.strip() for x in saved.split(",") if x.strip()]
        known = {a.email.casefold() for a in self.list_accounts()}
        added = [Account.create(email, email) for email in emails if email.casefold() not in known]
        if added:
            self._write(self.accounts_path, [a.to_dict() for a in self.list_accounts() + added])
        return added

    # Backwards-compatible convenience names.
    list = list_accounts
    add = add_account
    def save_all(self, accounts):
        self._write(self.accounts_path, [account.to_dict() for account in accounts])
