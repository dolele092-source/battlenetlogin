import json
import pytest
from bnet_switcher.core import store as store_module
from bnet_switcher.core.models import Account, AppSettings
from bnet_switcher.core.store import AccountStore


class CryptoStub:
    pass


def test_crud_and_duplicate(tmp_path):
    store = AccountStore(tmp_path)
    account = store.add_account(Account.create("A", "a@example.com"))
    with pytest.raises(ValueError):
        store.add_account(Account.create("Again", "A@EXAMPLE.COM"))
    account.memo = "note"
    store.update_account(account)
    assert store.get_account(account.id).memo == "note"
    assert store.delete_account(account.id)
    assert store.list_accounts() == []


def test_password_stored_encrypted(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "protect_str", lambda s: b"ENC:" + s.encode())
    monkeypatch.setattr(store_module, "unprotect_str", lambda b: b[4:].decode())
    store = AccountStore(tmp_path)
    account = Account.create("A", "a@example.com")
    store.set_password(account, "super-secret")
    store.add_account(account)
    assert store.get_password(account) == "super-secret"
    assert "super-secret" not in store.accounts_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("missing_password", [None, ""])
def test_add_reactivates_hidden_account_and_preserves_its_history(tmp_path, missing_password):
    store = AccountStore(tmp_path)
    hidden = store.add_account(Account.create(
        "Old", "player@example.com", encrypted_password=missing_password,
        tags=["old"], memo="old", battletag="Old#1234",
        has_session=True, session_updated_at="2026-01-01", last_login_at="2026-01-02",
    ))
    new = Account.create(
        "Player", "PLAYER@example.com", encrypted_password=store.encrypt_password(" new pass "),
        battletag="Player#1234", tags=["wow"], memo="new", favorite=True, excluded=True,
    )
    saved = store.add_account(new)
    assert saved.id == hidden.id
    assert saved.has_session
    assert saved.session_updated_at == hidden.session_updated_at
    assert saved.last_login_at == hidden.last_login_at
    assert (saved.email, saved.nickname, saved.battletag) == (new.email, new.nickname, new.battletag)
    assert (saved.tags, saved.memo, saved.favorite, saved.excluded) == (["wow"], "new", True, True)
    assert store.get_password(saved) == " new pass "
    assert AccountStore(tmp_path).list_accounts() == [saved]
    with pytest.raises(ValueError, match="이미 등록된 이메일입니다"):
        store.add_account(new)


def test_add_rejects_visible_duplicate_even_if_legacy_hidden_row_comes_first(tmp_path):
    store = AccountStore(tmp_path)
    hidden = Account.create("Hidden", "player@example.com")
    visible = Account.create("Visible", "PLAYER@example.com", encrypted_password="encrypted")
    store.save_all([hidden, visible])

    with pytest.raises(ValueError, match="이미 등록된 이메일입니다"):
        store.add_account(Account.create("New", "Player@example.com", encrypted_password="encrypted"))

    assert store.list_accounts() == [hidden, visible]


def test_battletag_defaults_empty_for_old_accounts_and_updates_existing_account(tmp_path):
    store = AccountStore(tmp_path)
    store.accounts_path.write_text(json.dumps([
        {"id": "old", "nickname": "Legacy", "email": "legacy@example.com", "memo": "keep"},
    ]), encoding="utf-8")
    assert store.get_account("old").battletag == ""
    assert store.set_battletag("missing", "Unused#1234") is None
    updated = store.set_battletag("old", "홍길동#12345")
    assert updated.battletag == "홍길동#12345"
    assert updated.memo == "keep"
    assert AccountStore(tmp_path).get_account("old") == updated


def test_excluded_defaults_false_for_legacy_account_and_persists(tmp_path):
    store = AccountStore(tmp_path)
    store.accounts_path.write_text(json.dumps([
        {"id": "old", "nickname": "Legacy", "email": "legacy@example.com", "memo": "keep"},
    ]), encoding="utf-8")
    assert not store.get_account("old").excluded
    assert store.set_excluded("missing", True) is None
    updated = store.set_excluded("old", True)
    assert updated.excluded and updated.memo == "keep"
    assert AccountStore(tmp_path).get_account("old") == updated
    assert not store.set_excluded("old", False).excluded


def test_nested_saved_emails(tmp_path):
    config = tmp_path / "Battle.net.config"
    config.write_text(json.dumps({"Client": {"SavedAccountNames": "a@x, b@x"}}), encoding="utf-8")
    store = AccountStore(tmp_path / "store")
    assert [a.email for a in store.import_saved_emails(config)] == ["a@x", "b@x"]
    assert store.import_saved_emails(config) == []
    assert store.import_saved_emails(tmp_path / "missing") == []


def test_settings_persistence(tmp_path):
    store = AccountStore(tmp_path)
    settings = AppSettings(bnet_install_dir="abc", login_timeout_sec=44)
    store.save_settings(settings)
    assert store.load_settings() == settings


def test_email_masking_defaults_to_on_for_legacy_settings_and_persists_opt_out(tmp_path):
    store = AccountStore(tmp_path)
    assert store.load_settings().mask_emails is True
    store.settings_path.write_text('{"login_timeout_sec": 44}', encoding="utf-8")
    settings = store.load_settings()
    assert settings.mask_emails is True
    assert settings.login_timeout_sec == 44

    settings.mask_emails = False
    store.save_settings(settings)
    assert json.loads(store.settings_path.read_text(encoding="utf-8"))["mask_emails"] is False
    assert AccountStore(tmp_path).load_settings() == settings
