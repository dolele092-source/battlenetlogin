import os
from datetime import datetime
from time import monotonic
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton
from bnet_switcher.core.auto_login import BattleTagBatchItem, BattleTagBatchResult, EXCLUDED_ACCOUNT_MESSAGE
from bnet_switcher.core.store import AccountStore
from bnet_switcher.core.models import Account
from bnet_switcher.core.session_manager import SessionManager
from bnet_switcher.ui.main_window import MainWindow
from bnet_switcher.ui.dialogs import AccountDialog, BattleTagExtractDialog, SettingsDialog
from bnet_switcher.ui.worker import ActionWorker


def wait_for(predicate):
    deadline = monotonic() + 4
    while not predicate() and monotonic() < deadline:
        QTest.qWait(10)
    assert predicate()


def test_widgets_filter_import_isolated(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = AccountStore(tmp_path / "store")
    sessions = SessionManager(tmp_path / "roaming", tmp_path / "local", tmp_path / "data", registry_backend=object())
    login_time = "2026-01-15T10:30:50+00:00"
    alpha = store.add_account(Account.create(
        "Alpha", "alpha@example.com", encrypted_password="encrypted",
        tags=["wow"], last_login_at=login_time, battletag="HeroTag#12345",
    ))
    store.add_account(Account.create("Beta", "beta@example.com", encrypted_password="encrypted", favorite=True))
    store.add_account(Account.create(
        "Hidden", "hidden@example.com", tags=["wow"], favorite=True, has_session=True,
    ))
    preferences = store.load_settings()
    preferences.last_active_account_id = alpha.id
    store.save_settings(preferences)
    window = MainWindow(store, sessions)
    assert window.table.columnCount() == 8
    assert [window.table.horizontalHeaderItem(col).text() for col in range(8)] == [
        "★", "제외", "별명", "배틀태그", "이메일", "태그", "상태", "마지막 로그인",
    ]
    assert window.table.rowCount() == 2
    assert window.filter_accounts("hidden@example.com") == []
    assert [a.nickname for a in window.filter_accounts("wow")] == ["Alpha"]
    assert [a.nickname for a in window.filter_accounts("", favorites=True)] == ["Beta"]
    assert window.active.text() == "활성 계정: Alpha (alpha@example.com)"
    window.search.setText("herotag#12345")
    assert window.table.rowCount() == 1
    assert window.table.item(0, 3).text() == "HeroTag#12345"
    expected_time = datetime.fromisoformat(login_time).astimezone().strftime("%Y-%m-%d %H:%M")
    assert window.table.item(0, 7).text() == expected_time
    dialog = AccountDialog(alpha, window)
    assert dialog.battletag.text() == "HeroTag#12345"
    dialog.battletag.setText("홍길동 #12345")
    assert dialog.result_account().battletag == "홍길동#12345"
    settings = SettingsDialog(store.load_settings(), lambda: False, window)
    assert dialog.windowTitle()
    assert settings.windowTitle()
    config = tmp_path / "Battle.net.config"
    config.write_text('{"Client":{"SavedAccountNames":"old@example.com"}}', encoding="utf-8")
    assert [a.email for a in store.import_saved_emails(config)] == ["old@example.com"]
    window.search.setText("old@example.com")
    assert window.table.rowCount() == 0
    window.close(); dialog.close(); settings.close()


def test_account_buttons_route_the_selected_sorted_row_through_worker(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = AccountStore(tmp_path / "store")
    sessions = SessionManager(tmp_path / "roaming", tmp_path / "local", tmp_path / "data", registry_backend=object())
    store.add_account(Account.create("First", "first@example.com", encrypted_password="encrypted", battletag="Alpha#1234"))
    target = store.add_account(Account.create(
        "Second", "second@example.com", encrypted_password="encrypted", battletag="Zulu#5678",
    ))
    window = MainWindow(store, sessions)
    window.table.sortItems(3, Qt.DescendingOrder)
    assert window.table.columnCount() == 8 and window.table.item(0, 3).text() == target.battletag

    def response(account, **_kwargs):
        assert account.id == target.id
        assert not window.service.cancel_event.is_set()
        return True, f"{account.nickname} 완료"

    switch = Mock(side_effect=response)
    fill = Mock(side_effect=response)
    save = Mock(side_effect=response)
    monkeypatch.setattr(window.service, "switch_account", switch)
    monkeypatch.setattr(window.service, "fill_open_login_window", fill)
    monkeypatch.setattr(window.service, "save_current_session", save)
    buttons = {button.text(): button for button in window.findChildren(QPushButton)}
    cases = [
        ("로그인 / 전환 (하이브리드)", switch, {"_preserve_cancel": True}),
        ("강제 재로그인", switch, {"force_relogin": True, "_preserve_cancel": True}),
        ("로그인 창에 지금 입력", fill, {"_preserve_cancel": True}),
        ("현재 세션 저장", save, {}),
    ]
    try:
        for label, action, kwargs in cases:
            window.table.setCurrentCell(0, 2)
            assert window.selected_account() == target
            action.reset_mock()
            window.service.cancel_event.set()
            buttons[label].click()
            wait_for(lambda: window.worker is None)
            action.assert_called_once_with(target, **kwargs)
            assert window.message.text() == "Second 완료"

        switch.reset_mock()
        window.table.setCurrentCell(0, 6)
        window.table.itemDoubleClicked.emit(window.table.item(0, 6))
        wait_for(lambda: window.worker is None)
        switch.assert_called_once_with(target, _preserve_cancel=True)
        window.table.clearSelection()
        assert window.selected_account() is None
    finally:
        if window.worker is not None:
            window.worker.wait(5000)
            app.processEvents()
        window.close()


def test_table_toggles_persisted_exclusion_and_login_actions_show_notice(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = AccountStore(tmp_path / "store")
    sessions = SessionManager(tmp_path / "roaming", tmp_path / "local", tmp_path / "data", registry_backend=object())
    account = store.add_account(Account.create("Player", "player@example.com", encrypted_password="encrypted"))
    window = MainWindow(store, sessions)
    window.show()
    app.processEvents()
    switch, fill = Mock(), Mock()
    monkeypatch.setattr(window.service, "switch_account", switch)
    monkeypatch.setattr(window.service, "fill_open_login_window", fill)
    buttons = {button.text(): button for button in window.findChildren(QPushButton)}

    def click_exclusion():
        cell = window.table.visualItemRect(window.table.item(0, 1))
        QTest.mouseClick(window.table.viewport(), Qt.LeftButton, pos=cell.center())

    try:
        assert window.table.item(0, 1).text() == "☐"
        click_exclusion()
        assert window.table.item(0, 1).text() == "☑"
        assert AccountStore(store.root).get_account(account.id).excluded

        assert window.selected_account().id == account.id
        for label in ("로그인 / 전환 (하이브리드)", "강제 재로그인", "로그인 창에 지금 입력"):
            window.message.clear()
            buttons[label].click()
            assert window.message.text() == EXCLUDED_ACCOUNT_MESSAGE
        window.message.clear()
        window.table.itemDoubleClicked.emit(window.table.item(0, 2))
        assert window.message.text() == EXCLUDED_ACCOUNT_MESSAGE
        assert window.worker is None
        switch.assert_not_called()
        fill.assert_not_called()

        click_exclusion()
        assert window.table.item(0, 1).text() == "☐"
        assert not AccountStore(store.root).get_account(account.id).excluded
    finally:
        window.close()


def test_account_dialog_requires_new_password_and_supports_exclusion(monkeypatch):
    app = QApplication.instance() or QApplication([])
    warning = Mock()
    monkeypatch.setattr(QMessageBox, "warning", warning)
    dialog = AccountDialog()
    dialog.nickname.setText("Player")
    dialog.email.setText("player@example.com")
    save = next(button for button in dialog.findChildren(QPushButton) if button.text() == "저장")
    for blank in ("", "  "):
        dialog.password.setText(blank)
        save.click()
        assert dialog.result() == dialog.DialogCode.Rejected
    assert warning.call_count == 2
    dialog.password.setText(" password ")
    dialog.excluded.setChecked(True)
    save.click()
    assert dialog.result() == dialog.DialogCode.Accepted
    assert dialog.password_value() == (" password ", False)
    assert dialog.result_account().excluded

    edit = AccountDialog(dialog.result_account())
    assert edit.excluded.isChecked()
    assert "목록에서 숨겨짐" in edit.clear_password.text()
    edit.clear_password.setChecked(True)
    assert edit.password_value() == ("", True)
    assert not edit.password.isEnabled()
    edit.close()


def test_battletag_dialog_uses_passwords_exclusions_and_live_mode_counts(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = AccountStore(tmp_path / "store")
    sessions = SessionManager(tmp_path / "roaming", tmp_path / "local", tmp_path / "data", registry_backend=object())
    new = store.add_account(Account.create("New", "new@example.com", encrypted_password="encrypted"))
    existing = store.add_account(Account.create(
        "Known", "known@example.com", encrypted_password="encrypted", battletag="Known#1234", excluded=True,
    ))
    hidden = store.add_account(Account.create("Unavailable", "unavailable@example.com", has_session=True))
    window = MainWindow(store, sessions)
    window.search.setText(new.email)
    window.table.setCurrentCell(0, 2)

    def inspect_dialog(dialog):
        assert dialog.unregistered.isChecked()
        assert dialog.mode == "unregistered"
        assert dialog.unregistered.text() == "등록되어 있지 않은 계정만 추출"
        assert dialog.all_accounts.text() == "모든 계정 추출"
        assert dialog.target_count.text() == "추출 대상: 1개 (제외: 0개)"
        assert dialog.save_session.isChecked()
        assert not dialog.fill_empty_nickname.isChecked()
        assert dialog.current_window.isEnabled()
        items = {item.data(Qt.UserRole): item for item in (
            dialog.account_list.item(index) for index in range(dialog.account_list.count())
        )}
        assert hidden.id not in items
        assert items[new.id].checkState() == Qt.Checked
        assert items[existing.id].checkState() == Qt.Unchecked

        items[new.id].setCheckState(Qt.Unchecked)
        assert dialog.target_count.text() == "추출 대상: 0개 (제외: 1개)"
        assert not dialog.extract.isEnabled()
        assert not dialog.current_window.isEnabled()
        dialog.all_accounts.click()
        assert dialog.mode == "all"
        assert dialog.target_count.text() == "추출 대상: 0개 (제외: 2개)"
        items[existing.id].setCheckState(Qt.Checked)
        assert dialog.target_count.text() == "추출 대상: 1개 (제외: 1개)"
        assert dialog.extract.isEnabled()
        dialog.unregistered.click()
        assert dialog.target_count.text() == "추출 대상: 0개 (제외: 1개)"
        return dialog.DialogCode.Rejected

    monkeypatch.setattr(BattleTagExtractDialog, "exec", inspect_dialog)
    assert window.extract_battletag_button.isEnabled()
    window.extract_battletags()
    assert store.get_account(new.id).excluded
    assert not store.get_account(existing.id).excluded
    assert window.table.item(0, 1).text() == "☑"
    window.close()


def test_worker_routes_and_restores_service_status():
    from types import SimpleNamespace

    app = QApplication.instance() or QApplication([])
    previous_status = lambda message: None
    service = SimpleNamespace(status=previous_status)

    def run_action(_emit):
        service.status("로그인 창 대기 중")
        return True, "완료"

    worker = ActionWorker(run_action, service)
    status = QSignalSpy(worker.status_changed)
    completed = QSignalSpy(worker.completed)
    worker.start()
    assert worker.wait(5000)
    assert status.count() == 1
    assert status.at(0) == ["로그인 창 대기 중"]
    assert completed.at(0) == [True, "완료"]
    assert service.status is previous_status


def test_battletag_worker_refreshes_table_before_cancellation_and_shows_summary(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    store = AccountStore(tmp_path / "store")
    sessions = SessionManager(tmp_path / "roaming", tmp_path / "local", tmp_path / "data", registry_backend=object())
    saved = store.add_account(Account.create("Saved", "saved@example.com", encrypted_password="encrypted"))
    pending = store.add_account(Account.create("Pending", "pending@example.com", encrypted_password="encrypted"))
    window = MainWindow(store, sessions)
    window.search.setText(saved.email)
    summaries = []

    def extract(mode, save_session, fill_empty_nickname, *, progress_callback, _preserve_cancel):
        assert (mode, save_session, fill_empty_nickname) == ("unregistered", True, False)
        assert _preserve_cancel
        window.service.status("[1/2] saved@example.com 배틀태그 추출 중…")
        account = store.set_battletag(saved.id, "Saved#1234")
        saved_item = BattleTagBatchItem(account.id, account.email, account.nickname, "extracted", account.battletag, "저장됨")
        progress_callback(saved_item)
        assert window.service.cancel_event.wait(5)
        skipped = BattleTagBatchItem(pending.id, pending.email, pending.nickname, "skipped", "", "취소됨")
        return True, "배틀태그 추출 취소 · 성공 1개 · 건너뜀 1개", BattleTagBatchResult([saved_item, skipped], True)

    monkeypatch.setattr(BattleTagExtractDialog, "exec", lambda dialog: dialog.DialogCode.Accepted)
    monkeypatch.setattr(window.service, "extract_battletags_batch", extract)
    monkeypatch.setattr(QMessageBox, "exec", lambda box: summaries.append((box.text(), box.detailedText())))

    window.extract_battletags()
    try:
        wait_for(lambda: window.table.item(0, 3).text() == "Saved#1234")
        assert window.worker is not None
        assert window.message.text() == "[1/2] saved@example.com 배틀태그 추출 중…"
        assert window.cancel.isEnabled()
        window.cancel.click()
        wait_for(lambda: bool(summaries))
        (message, details), = summaries
        assert "성공 1개" in message
        assert "saved@example.com · 성공 · Saved#1234" in details
        assert "pending@example.com · 건너뜀" in details
        assert store.get_account(saved.id).battletag == "Saved#1234"
        assert window.worker is None
    finally:
        window.service.cancel()
        if window.worker is not None:
            window.worker.wait(5000)
            app.processEvents()
        window.close()
