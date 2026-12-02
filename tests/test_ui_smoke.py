import json
import os
from datetime import datetime
from time import monotonic
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QLineEdit, QMessageBox, QPushButton
from bnet_switcher.core.auto_login import BattleTagBatchItem, BattleTagBatchResult, EXCLUDED_ACCOUNT_MESSAGE
from bnet_switcher.core.crypto import CryptoError
from bnet_switcher.core.store import AccountStore
from bnet_switcher.core.models import Account
from bnet_switcher.core.session_manager import SessionManager
from bnet_switcher.core.spreadsheet_sync import (
    FILE_LOCKED_MESSAGE, ColumnMapping, SpreadsheetError, SpreadsheetOpenError, load_spreadsheet,
    upsert_account_to_spreadsheet,
)
from bnet_switcher.ui import main_window as main_window_module
from bnet_switcher.ui.main_window import MainWindow, mask_email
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
    assert window.active.text() == "활성 계정: Alpha (al***@e******.com)"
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


def test_account_dialog_shows_checked_spreadsheet_option_for_new_linked_account():
    app = QApplication.instance() or QApplication([])
    dialog = AccountDialog(has_linked_spreadsheet=True)
    checkbox = dialog.write_to_spreadsheet
    assert checkbox.text() == "연결된 파일(.cell/엑셀)에도 함께 추가"
    assert checkbox.isChecked() and not checkbox.isHidden()
    assert AccountDialog().write_to_spreadsheet is None
    assert AccountDialog(Account.create("Player", "player@example.com"), has_linked_spreadsheet=True).write_to_spreadsheet is None
    dialog.close()


@pytest.fixture
def add_window(tmp_path):
    app = QApplication.instance() or QApplication([])
    window = MainWindow(AccountStore(tmp_path / "store"))
    yield window
    if window.worker is not None:
        window.worker.wait(5000)
        app.processEvents()
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(window, QEvent.DeferredDelete)


@pytest.mark.parametrize(("email", "masked"), [
    ("player123@gmail.com", "pl*******@g****.com"),
    ("ab@xy.net", "a*@x*.net"),
    ("a@x.io", "*@*.io"),
    ("hero@sub.game.dev", "he**@s*******.dev"),
    ("xy@localhost", "x*@l********"),
    ("한글이름@호스트.한국", "한글**@호**.한국"),
    ("", ""),
    ("no-at-sign", "**********"),
    ("a@@x.io", "*******"),
    ("@x.io", "*****"),
    ("ab@a..io", "********"),
    ("a@x.invalid/path", "****************"),
])
def test_mask_email(email, masked):
    assert mask_email(email) == masked


def account_cell(window, account, column):
    return next(
        item for row in range(window.table.rowCount())
        if (item := window.table.item(row, column)).data(Qt.UserRole) == account.id
    )


def click_account_cell(window, account, column, click=QTest.mouseClick):
    item = account_cell(window, account, column)
    click(window.table.viewport(), Qt.LeftButton, pos=window.table.visualItemRect(item).center())


def test_battletag_cell_copies_and_empty_cell_keeps_clipboard(add_window, monkeypatch):
    window = add_window
    store = window.store
    player = store.add_account(Account.create(
        "Player", "player@example.com", encrypted_password="encrypted", battletag="홍길동#12345",
    ))
    empty = store.add_account(Account.create("Empty", "empty@example.com", encrypted_password="encrypted"))
    window.refresh()
    window.show()
    clipboard = Mock()
    switch = Mock()
    monkeypatch.setattr(main_window_module, "QApplication", Mock(clipboard=Mock(return_value=clipboard)))
    monkeypatch.setattr(window, "switch", switch)

    assert account_cell(window, player, 3).toolTip() == "클릭하여 배틀태그 복사"
    assert not account_cell(window, empty, 3).toolTip()
    click_account_cell(window, player, 3)
    assert window.message.text() == "배틀태그 복사됨: 홍길동#12345"
    click_account_cell(window, empty, 3)
    clipboard.setText.assert_called_once_with("홍길동#12345")
    assert window.message.text() == "배틀태그 복사됨: 홍길동#12345"

    click_account_cell(window, player, 3)
    double_clicked = QSignalSpy(window.table.itemDoubleClicked)
    click_account_cell(window, player, 3, QTest.mouseDClick)
    assert double_clicked.count() == 1
    switch.assert_not_called()


def test_email_mask_reveals_one_row_and_persists_global_toggle(add_window):
    window = add_window
    store = window.store
    player = store.add_account(Account.create("Player", "player123@gmail.com", encrypted_password="encrypted"))
    other = store.add_account(Account.create("Other", "plover@example.net", encrypted_password="encrypted"))
    settings = store.load_settings()
    settings.last_active_account_id = player.id
    store.save_settings(settings)
    window.refresh()
    window.show()
    window.table.sortItems(4, Qt.AscendingOrder)

    player_mask = "pl*******@g****.com"
    other_mask = "pl****@e******.net"
    button = window.mask_email_button
    assert button.text() == "이메일 가리기" and button.isChecked()
    assert account_cell(window, player, 4).text() == player_mask
    assert account_cell(window, other, 4).text() == other_mask
    assert account_cell(window, player, 4).toolTip() == "클릭하여 이메일 보기"
    assert window.active.text() == f"활성 계정: Player ({player_mask})"
    saved_settings = store.settings_path.read_bytes()

    window.search.setText(player.email.upper())
    assert window.table.rowCount() == 1 and window.table.item(0, 4).text() == player_mask
    window.search.clear()
    click_account_cell(window, player, 4)
    assert window.selected_account() == player and window.table.currentColumn() == 4
    assert account_cell(window, player, 4).text() == player.email
    assert account_cell(window, other, 4).text() == other_mask
    assert account_cell(window, player, 4).toolTip() == "클릭하여 이메일 가리기"
    assert window.active.text() == f"활성 계정: Player ({player.email})"
    assert store.settings_path.read_bytes() == saved_settings

    click_account_cell(window, player, 4)
    assert window.selected_account() == player
    assert account_cell(window, player, 4).text() == player_mask
    assert account_cell(window, player, 4).toolTip() == "클릭하여 이메일 보기"
    assert window.active.text() == f"활성 계정: Player ({player_mask})"

    click_account_cell(window, other, 4)
    assert window._revealed_email_ids == {other.id}
    button.click()
    assert not button.isChecked() and not window._revealed_email_ids
    click_account_cell(window, other, 4)
    assert not window._revealed_email_ids
    assert account_cell(window, player, 4).text() == player.email
    assert account_cell(window, other, 4).text() == other.email
    assert not account_cell(window, player, 4).toolTip()
    assert window.active.text() == f"활성 계정: Player ({player.email})"
    assert json.loads(store.settings_path.read_text(encoding="utf-8"))["mask_emails"] is False

    reopened = MainWindow(AccountStore(store.root))
    try:
        assert not reopened.mask_email_button.isChecked()
        assert account_cell(reopened, player, 4).text() == player.email
        assert reopened.active.text() == f"활성 계정: Player ({player.email})"
    finally:
        reopened.close()
        reopened.deleteLater()
        QCoreApplication.sendPostedEvents(reopened, QEvent.DeferredDelete)

    button.click()
    assert button.isChecked() and store.load_settings().mask_emails
    assert account_cell(window, other, 4).text() == other_mask
    assert window.active.text() == f"활성 계정: Player ({player_mask})"


def test_email_mask_also_covers_imported_nickname_that_equals_email(add_window):
    window = add_window
    store = window.store
    account = store.add_account(Account.create("USER@EXAMPLE.COM", "user@example.com", encrypted_password="encrypted"))
    settings = store.load_settings()
    settings.last_active_account_id = account.id
    store.save_settings(settings)
    window.refresh()

    assert account_cell(window, account, 2).text() == "us**@e******.com"
    assert window.active.text() == "활성 계정: us**@e******.com (us**@e******.com)"
    window.mask_email_button.click()
    assert account_cell(window, account, 2).text() == account.nickname


def test_email_mask_save_failure_keeps_last_saved_state(add_window, monkeypatch):
    window = add_window
    account = window.store.add_account(Account.create("Player", "player@example.com", encrypted_password="encrypted"))
    window.refresh()
    monkeypatch.setattr(window.store, "save_settings", Mock(side_effect=OSError("isolated failure")))

    window.mask_email_button.click()

    assert window.mask_email_button.isChecked()
    assert account_cell(window, account, 4).text() == "pl****@e******.com"
    assert window.message.text() == "이메일 가리기 설정을 저장하지 못했습니다."


def test_only_data_columns_can_switch_on_double_click(add_window, monkeypatch):
    window = add_window
    account = window.store.add_account(Account.create("Player", "player@example.com", encrypted_password="encrypted"))
    window.refresh()
    window.show()
    switch = Mock()
    monkeypatch.setattr(window, "switch", switch)

    for column in range(window.table.columnCount()):
        switch.reset_mock()
        item = account_cell(window, account, column)
        window.table.itemDoubleClicked.emit(item)
        if column in (2, 5, 6, 7):
            switch.assert_called_once_with()
        else:
            switch.assert_not_called()

    switch.reset_mock()
    click_account_cell(window, account, 4)
    double_clicked = QSignalSpy(window.table.itemDoubleClicked)
    click_account_cell(window, account, 4, QTest.mouseDClick)
    assert double_clicked.count() == 1
    del double_clicked
    switch.assert_not_called()

    window.mask_email_button.click()
    click_account_cell(window, account, 4)
    click_account_cell(window, account, 4, QTest.mouseDClick)
    switch.assert_called_once_with()


def fill_add_dialog(monkeypatch, *, favorite=False, write_to_file=True):
    def accept(dialog):
        dialog.nickname.setText("Zulu")
        dialog.email.setText("PLAYER@example.com")
        dialog.password.setText(" 001 exact ")
        dialog.battletag.setText("Player #1234")
        dialog.tags.setText("wow, ow")
        dialog.favorite.setChecked(favorite)
        if dialog.write_to_spreadsheet is not None:
            assert dialog.write_to_spreadsheet.isChecked()
            if not write_to_file:
                dialog.write_to_spreadsheet.setChecked(False)
        dialog._validate()
        return dialog.result()

    monkeypatch.setattr(AccountDialog, "exec", accept)


@pytest.mark.parametrize(("favorites", "query", "account_favorite", "remaining_query", "remaining_favorites"), [
    (True, "", False, "", False),
    (False, "no match", False, "", False),
    (True, "no match", False, "", False),
    (True, "PLAYER#1234", True, "PLAYER#1234", True),
])
def test_add_selects_sorted_row_and_clears_only_blocking_filters(
    add_window, monkeypatch, favorites, query, account_favorite, remaining_query, remaining_favorites,
):
    window = add_window
    store = window.store
    store.add_account(Account.create("Alpha", "alpha@example.com", encrypted_password="encrypted", favorite=True))
    window.table.sortItems(2, Qt.AscendingOrder)
    if favorites:
        window.fav_button.click()
    window.search.setText(query)
    scroll = Mock(wraps=window.table.scrollToItem)
    monkeypatch.setattr(window.table, "scrollToItem", scroll)
    fill_add_dialog(monkeypatch, favorite=account_favorite)

    add = next(button for button in window.findChildren(QPushButton) if button.text() == "+ 계정 추가")
    add.click()

    assert window.search.text() == remaining_query
    assert window.favorite_only == window.fav_button.isChecked() == remaining_favorites
    assert window.selected_account().email == "PLAYER@example.com"
    assert window.table.currentRow() == (0 if remaining_query else 1)
    scroll.assert_called_once_with(window.table.currentItem())
    assert window.message.text() == "'Zulu' 계정을 추가했습니다."


def test_add_existing_hidden_account_shows_it_and_warns_on_visible_duplicate(add_window, monkeypatch):
    window = add_window
    store = window.store
    hidden = store.add_account(Account.create("Hidden", "player@example.com", has_session=True))
    window.refresh()
    assert window.table.rowCount() == 0
    warning = Mock()
    monkeypatch.setattr(QMessageBox, "warning", warning)
    fill_add_dialog(monkeypatch)

    window.add_account()

    selected = window.selected_account()
    assert window.table.rowCount() == 1
    assert selected.id == hidden.id and selected.has_session
    assert selected.nickname == "Zulu" and selected.battletag == "Player#1234"
    assert store.get_password(selected) == " 001 exact "
    warning.assert_not_called()

    window.add_account()

    warning.assert_called_once_with(window, "계정 추가", "이미 등록된 이메일입니다")
    assert store.list_accounts() == [selected]


@pytest.mark.parametrize(("method", "error", "message"), [
    ("add_account", OSError("write error"), "계정 데이터를 읽거나 저장할 수 없습니다."),
    ("encrypt_password", CryptoError("DPAPI error"), "비밀번호를 암호화할 수 없습니다."),
])
def test_add_reports_encryption_and_storage_errors(add_window, monkeypatch, method, error, message):
    warning = Mock()
    monkeypatch.setattr(QMessageBox, "warning", warning)
    monkeypatch.setattr(add_window.store, method, Mock(side_effect=error))
    fill_add_dialog(monkeypatch)

    add_window.add_account()

    warning.assert_called_once_with(add_window, "계정 추가", message)
    assert add_window.table.rowCount() == 0


@pytest.mark.parametrize("mode", ["csv", "opt-out", "locked", "password"])
def test_add_saves_and_selects_before_background_spreadsheet_write(
    add_window, tmp_path, monkeypatch, mode,
):
    window = add_window
    store = window.store
    monkeypatch.setenv("BNET_SWITCHER_DATA_DIR", str(store.root))
    path = tmp_path / ("accounts.cell" if mode in ("locked", "password") else "accounts.csv")
    source = b"email,password,nickname\n"
    path.write_bytes(source)
    settings = store.load_settings()
    settings.spreadsheet_path = str(path)
    settings.spreadsheet_sheet = "CSV" if path.suffix == ".csv" else "계정"
    settings.spreadsheet_col_email = 0
    settings.spreadsheet_col_password = 1
    settings.spreadsheet_col_nickname = 2
    store.save_settings(settings)
    fill_add_dialog(monkeypatch, write_to_file=(mode != "opt-out"))

    warning = Mock()
    prompt = Mock(return_value=("doc pass", True))
    monkeypatch.setattr(QMessageBox, "warning", warning)
    monkeypatch.setattr(QInputDialog, "getText", prompt)
    upsert = Mock(wraps=upsert_account_to_spreadsheet)
    if mode == "locked":
        upsert.side_effect = SpreadsheetError(FILE_LOCKED_MESSAGE)
    elif mode == "password":
        upsert.side_effect = [SpreadsheetOpenError("문서 암호를 입력해 주세요."), None]
    monkeypatch.setattr(main_window_module, "upsert_account_to_spreadsheet", upsert)
    run_worker = window._run

    def start_worker(*args, **kwargs):
        saved = window.selected_account()
        assert saved.nickname == "Zulu" and store.get_account(saved.id) == saved
        assert window.message.text() == "'Zulu' 계정을 추가했습니다." or prompt.called
        assert kwargs["spreadsheet"]
        run_worker(*args, **kwargs)

    monkeypatch.setattr(window, "_run", start_worker)
    window.add_account()
    wait_for(lambda: window.worker is None)

    account = window.selected_account()
    assert account is not None and store.get_password(account) == " 001 exact "
    mapping = ColumnMapping(True, 0, 1, nickname_col=2)
    if mode == "opt-out":
        upsert.assert_not_called()
        assert path.read_bytes() == source
        assert window.message.text() == "'Zulu' 계정을 추가했습니다."
    elif mode == "locked":
        upsert.assert_called_once_with(str(path), account, " 001 exact ", mapping, "계정", "")
        warning.assert_called_once_with(window, "연결된 파일", f"계정은 앱에 저장되었습니다.\n{FILE_LOCKED_MESSAGE}")
        assert path.read_bytes() == source
    elif mode == "password":
        assert upsert.call_count == 2
        assert upsert.call_args.args == (str(path), account, " 001 exact ", mapping, "계정", "doc pass")
        assert prompt.call_args.args[-1] == QLineEdit.Password
    else:
        upsert.assert_called_once_with(str(path), account, " 001 exact ", mapping, "CSV", "")
        assert load_spreadsheet(path).rows == [
            ["email", "password", "nickname"], ["PLAYER@example.com", " 001 exact ", "Zulu"],
        ]
    if mode != "locked":
        warning.assert_not_called()
    if mode in ("csv", "password"):
        assert window.message.text() == "계정 추가 및 파일 반영 완료"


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
