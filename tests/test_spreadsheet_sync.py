import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, call

import msoffcrypto
import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font

from bnet_switcher.core.models import Account
from bnet_switcher.core.spreadsheet_sync import (
    FILE_LOCKED_MESSAGE, MISSING_BATTLETAG_COLUMN_MESSAGE, ColumnMapping, SpreadsheetError, SpreadsheetOpenError,
    SyncResult, detect_columns,
    load_spreadsheet, normalize_rows, sync_accounts_from_rows, write_battletags_to_spreadsheet,
)
from bnet_switcher.core.store import AccountStore


@pytest.mark.parametrize("header", [
    ["이메일", "비번", "별명", "게임", "비고"],
    ["Email Address", "PWD", "Nickname", "Group", "Notes"],
])
def test_detect_korean_and_english_headers(header):
    assert detect_columns([header, ["one@example.com", "0012"]]) == ColumnMapping(True, 0, 1, 2, 3, 4)


@pytest.mark.parametrize("heading", ["배틀태그", "BattleTag", "btag", "태그번호"])
def test_battletag_heading_is_distinct_from_nickname_and_syncs(tmp_path, heading):
    store = AccountStore(tmp_path)
    rows = [["email", "password", "nickname", heading], ["player@example.com", "demo", "별명", "Stored#12345"]]
    mapping = detect_columns(rows)
    assert mapping == ColumnMapping(True, 0, 1, nickname_col=2, battletag_col=3)
    sync_accounts_from_rows(store, rows, mapping)
    account, = store.list_accounts()
    assert (account.nickname, account.battletag) == ("별명", "Stored#12345")
    rows[1][3] = "Changed#54321"
    assert sync_accounts_from_rows(store, rows, mapping).updated == 1
    assert store.get_account(account.id).battletag == "Changed#54321"
    rows[1][3] = ""
    assert sync_accounts_from_rows(store, rows, mapping).updated == 0


@pytest.mark.parametrize(("saved", "update_existing", "expected"), [
    ("", False, "Fresh#54321"),
    ("Old#1234", False, "Old#1234"),
    ("Old#1234", True, "Fresh#54321"),
])
def test_sync_reads_battletag_from_mapped_tags_and_preserves_local_tags(tmp_path, saved, update_existing, expected):
    store = AccountStore(tmp_path)
    account = store.add_account(Account.create("Player", "player@example.com", battletag=saved, tags=["raid", "wow"]))
    store.set_password(account, "demo")
    mapping = ColumnMapping(True, 0, 1, tags_col=2)
    sync_accounts_from_rows(store, [["email", "password", "태그"], ["player@example.com", "demo", "Fresh#54321"]],
                            mapping, update_existing=update_existing)
    refreshed = store.get_account(account.id)
    assert refreshed.battletag == expected
    assert refreshed.tags == ["raid", "wow"]


def test_sync_keeps_normal_tag_lists_and_reads_a_standalone_battletag(tmp_path):
    store = AccountStore(tmp_path)
    rows = [
        ["email", "password", "태그"],
        ["tag@example.com", "demo", "HeroTag #12345"],
        ["mixed@example.com", "demo", "raid, Group#12345 / wow"],
        ["short@example.com", "demo", "Team#123"],
    ]
    sync_accounts_from_rows(store, rows, ColumnMapping(True, 0, 1, tags_col=2))
    standalone, mixed, short = store.list_accounts()
    assert (standalone.battletag, standalone.tags) == ("HeroTag#12345", [])
    assert (mixed.battletag, mixed.tags) == ("", ["raid", "Group#12345", "wow"])
    assert (short.battletag, short.tags) == ("", ["Team#123"])


def test_detect_headerless_columns():
    rows = [
        ["player", "first@example.org", "", "pass@word"],
        ["player", "second@example.org", "", "1234"],
    ]
    assert detect_columns(rows) == ColumnMapping(False, 1, 3)


@pytest.mark.parametrize(("value", "expected"), [
    (1234.0, [["1234"]]), ("001234", [["001234"]]), (None, []),
    ((("001234", None, 1234.5), (None, "", None)), [["001234", "", "1234.5"]]),
])
def test_normalize_hancell_values(value, expected):
    assert normalize_rows(value) == expected


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp949"])
def test_csv_end_to_end(tmp_path, encoding):
    path = tmp_path / "accounts.csv"
    content = '이메일,비밀번호,별명,메모\r\nfirst@example.com,0012,첫 계정,"메모, 하나"\r\n\r\n'.encode(encoding)
    path.write_bytes(content)
    data = load_spreadsheet(path)
    assert data.sheet_names == ["CSV"]
    assert data.selected_sheet == "CSV"
    store = AccountStore(tmp_path / "store")
    assert sync_accounts_from_rows(store, data.rows, detect_columns(data.rows)) == SyncResult(1, 0, 0, 1)
    account, = store.list_accounts()
    assert account.nickname == "첫 계정"
    assert account.memo == "메모, 하나"
    assert store.get_password(account) == "0012"
    assert path.read_bytes() == content


def test_sync_merges_and_preserves_account_state(tmp_path):
    store = AccountStore(tmp_path)
    original = Account.create(
        "Before", "original@example.com", favorite=True, has_session=True, excluded=True,
        session_updated_at="session-timestamp", last_login_at="login-timestamp",
        tags=["oldtag"], memo="old memo",
    )
    store.set_password(original, "old password")
    store.add_account(original)
    data = [
        ["email", "password", "nickname", "tags", "memo"],
        [" ORIGINAL@example.com ", " exact password ", "After", "wow / hearthstone,other", "updated memo"],
        ["new@example.com", "new secret", "", "", ""],
        ["NEW@example.com", "ignored duplicate", "Duplicate", "", ""],
        ["bad row"], [], ["", "", "", "", ""],
    ]
    mapping = detect_columns(data)
    result = sync_accounts_from_rows(store, data, mapping)
    assert result == SyncResult(1, 1, 4, 6)
    updated = store.get_account(original.id)
    assert updated.email == original.email
    assert updated.favorite and updated.has_session and updated.excluded
    assert updated.session_updated_at == original.session_updated_at
    assert updated.last_login_at == original.last_login_at
    assert updated.nickname == "After"
    assert updated.tags == ["wow", "hearthstone", "other"]
    assert updated.memo == "updated memo"
    assert store.get_password(updated) == " exact password "
    new = next(account for account in store.list_accounts() if account.id != original.id)
    assert new.nickname == "new"
    assert store.get_password(new) == "new secret"
    contents = store.accounts_path.read_text(encoding="utf-8")
    assert "exact password" not in contents and "new secret" not in contents
    assert sync_accounts_from_rows(store, data, mapping) == SyncResult(0, 0, 6, 6)


def test_sync_preserves_blank_fields_and_can_skip_existing(tmp_path):
    store = AccountStore(tmp_path)
    account = store.add_account(Account.create("Keep", "sample@example.com", tags=["keep"], memo="memo"))
    store.set_password(account, "stored password")
    mapping = ColumnMapping(False, 0, 1, 2, 3, 4)
    assert sync_accounts_from_rows(store, [["sample@example.com", "new password"]], mapping, False).skipped == 1
    assert sync_accounts_from_rows(store, [["sample@example.com", "", "", "", ""]], mapping, False).skipped == 1
    assert sync_accounts_from_rows(store, [["sample@example.com"]], ColumnMapping(False, 0, -1)).skipped == 1
    assert store.get_account(account.id) == account


def test_sync_clears_existing_password_and_skips_new_rows_with_blank_passwords(tmp_path):
    store = AccountStore(tmp_path)
    account = store.add_account(Account.create("Keep", "existing@example.com", battletag="Keep#1234", excluded=True))
    store.set_password(account, "stored password")
    rows = [
        ["existing@example.com", "  \t", "Should not update"],
        ["blank@example.com", "", "Should not import"],
        ["whitespace@example.com", " \t\n", "Should not import"],
        ["short-row@example.com"],
        ["valid@example.com", "", "Ignored duplicate"],
        ["valid@example.com", " exact password ", "Valid"],
    ]
    assert sync_accounts_from_rows(store, rows, ColumnMapping(False, 0, 1, 2)) == SyncResult(1, 1, 4, 6)
    existing, valid = store.list_accounts()
    assert existing == replace(account, encrypted_password=None)
    assert valid.nickname == "Valid"
    assert store.get_password(valid) == " exact password "


def test_sync_prefers_password_bearing_duplicate_over_clear_for_existing_account(tmp_path):
    store = AccountStore(tmp_path)
    account = store.add_account(Account.create("Keep", "existing@example.com"))
    store.set_password(account, "old password")
    rows = [["existing@example.com", ""], ["EXISTING@example.com", "new password"]]
    assert sync_accounts_from_rows(store, rows, ColumnMapping(False, 0, 1)) == SyncResult(0, 1, 1, 2)
    assert store.get_password(store.get_account(account.id)) == "new password"


def test_sync_missing_password_column_skips_all_rows_unless_explicitly_allowed(tmp_path):
    store = AccountStore(tmp_path)
    rows = [["sample@example.com", "Nickname"]]
    mapping = ColumnMapping(False, 0, -1, 1)
    with pytest.raises(SpreadsheetError, match="비밀번호 열"):
        mapping.validate()
    assert sync_accounts_from_rows(store, rows, mapping) == SyncResult(0, 0, 1, 1)
    assert store.list_accounts() == []
    assert sync_accounts_from_rows(store, rows, mapping, skip_without_password=False) == SyncResult(1, 0, 0, 1)
    account, = store.list_accounts()
    assert account.nickname == "Nickname" and account.encrypted_password is None


def test_password_column_cannot_also_be_saved_as_plaintext_metadata(tmp_path):
    store = AccountStore(tmp_path)
    mapping = ColumnMapping(False, 0, 1, memo_col=1)
    with pytest.raises(SpreadsheetError, match="비밀번호 열"):
        sync_accounts_from_rows(store, [["sample@example.com", "secret"]], mapping)
    assert not store.accounts_path.exists()


def test_legacy_settings_and_encrypted_workbook_password(tmp_path):
    store = AccountStore(tmp_path)
    store.settings_path.write_text('{"login_timeout_sec": 15, "obsolete": "ignore"}', encoding="utf-8")
    settings = store.load_settings()
    assert settings.login_timeout_sec == 15
    assert settings.spreadsheet_path == "" and not settings.spreadsheet_auto_sync_on_start
    assert store.get_spreadsheet_password(settings) is None
    store.set_spreadsheet_password(settings, "한셀 암호")
    store.save_settings(settings)
    assert "한셀 암호" not in store.settings_path.read_text(encoding="utf-8")
    recovered = store.load_settings()
    assert store.get_spreadsheet_password(recovered) == "한셀 암호"
    store.set_spreadsheet_password(recovered, None)
    assert store.get_spreadsheet_password(recovered) is None


@pytest.fixture
def xlsx_path(tmp_path):
    path = tmp_path / "accounts.xlsx"
    workbook = Workbook()
    workbook.active.title = "안내"
    workbook.active.append(["계정 시트를 선택하세요."])
    accounts = workbook.create_sheet("계정")
    accounts.append(["이메일", "비밀번호"])
    accounts.append(["sample@example.com", 123456.0])
    workbook.save(path)
    workbook.close()
    return path


def test_unencrypted_xlsx_selects_and_normalizes_sheets(xlsx_path):
    com_factory = Mock()
    default = load_spreadsheet(xlsx_path, com_factory=com_factory)
    assert default.sheet_names == ["안내", "계정"]
    assert default.selected_sheet == "안내"
    assert default.rows == [["계정 시트를 선택하세요."]]

    selected = load_spreadsheet(xlsx_path, sheet_name="계정", com_factory=com_factory)
    assert selected.sheet_names == default.sheet_names
    assert selected.selected_sheet == "계정"
    assert selected.rows == [["이메일", "비밀번호"], ["sample@example.com", "123456"]]
    assert detect_columns(selected.rows) == ColumnMapping(True, 0, 1)
    com_factory.assert_not_called()


def test_xlsx_reports_missing_sheet(xlsx_path):
    with pytest.raises(SpreadsheetError, match="연결된 시트를 찾을 수 없습니다"):
        load_spreadsheet(xlsx_path, sheet_name="없는 시트")


@pytest.fixture
def encrypted_xlsx_path(xlsx_path):
    encrypted = xlsx_path.with_name("encrypted.xlsx")
    with xlsx_path.open("rb") as source, encrypted.open("wb") as target:
        msoffcrypto.OfficeFile(source).encrypt("문서 암호", target)
    return encrypted


@pytest.mark.parametrize(("password", "message"), [
    ("", "파일에 암호가 걸려 있습니다. 문서 암호를 입력해 주세요."),
    ("wrong password", "파일 암호가 올바르지 않습니다. 암호를 다시 확인해 주세요."),
])
def test_encrypted_xlsx_requires_correct_password(encrypted_xlsx_path, password, message):
    with pytest.raises(SpreadsheetOpenError) as error:
        load_spreadsheet(encrypted_xlsx_path, password, "계정")
    assert str(error.value) == message


def test_encrypted_xlsx_decrypts_in_memory(encrypted_xlsx_path):
    original = encrypted_xlsx_path.read_bytes()
    com_factory = Mock()
    result = load_spreadsheet(encrypted_xlsx_path, "문서 암호", "계정", com_factory=com_factory)
    assert result.sheet_names == ["안내", "계정"]
    assert result.selected_sheet == "계정"
    assert result.rows == [["이메일", "비밀번호"], ["sample@example.com", "123456"]]
    assert encrypted_xlsx_path.read_bytes() == original
    com_factory.assert_not_called()


class FakeWorksheets:
    def __init__(self):
        self.sheets = [
            SimpleNamespace(Name="첫 시트", UsedRange=SimpleNamespace(Value=None)),
            SimpleNamespace(Name="계정", UsedRange=SimpleNamespace(Value=(("sample@example.com", 1234.0),))),
        ]
        self.Count = len(self.sheets)

    def __call__(self, index):
        return self.sheets[index - 1]


@pytest.fixture
def com_fixture(monkeypatch):
    import pythoncom

    calls = Mock()
    monkeypatch.setattr(pythoncom, "CoInitialize", calls.initialize)
    monkeypatch.setattr(pythoncom, "CoUninitialize", calls.uninitialize)
    workbook = SimpleNamespace(Worksheets=FakeWorksheets(), Close=calls.close)
    calls.open.return_value = workbook
    app = SimpleNamespace(Workbooks=SimpleNamespace(Open=calls.open), Quit=calls.quit)
    calls.factory.return_value = app
    return calls, app


def test_workbook_com_open_is_read_only_and_releases_resources(tmp_path, com_fixture):
    path = tmp_path / "accounts.cell"
    path.write_bytes(b"test workbook placeholder")
    calls, app = com_fixture
    result = load_spreadsheet(path, "file password", "계정", com_factory=calls.factory)
    assert result.sheet_names == ["첫 시트", "계정"]
    assert result.selected_sheet == "계정"
    assert result.rows == [["sample@example.com", "1234"]]
    assert app.Visible is False and app.DisplayAlerts is False
    assert app.AutomationSecurity == 3
    assert calls.mock_calls == [
        call.initialize(), call.factory("HCell.Application"),
        call.open(Filename=str(path), ReadOnly=True, Password="file password"),
        call.close(SaveChanges=False), call.quit(), call.uninitialize(),
    ]
    assert path.read_bytes() == b"test workbook placeholder"


@pytest.fixture
def battletag_store(tmp_path):
    store = AccountStore(tmp_path / "store")
    store.add_account(Account.create("Player", "player@example.com", battletag="테스트#12345"))
    store.add_account(Account.create("Empty", "empty@example.com"))
    return store


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-8", "cp949", "euc-kr"])
def test_csv_writeback_overwrites_third_tag_column_and_preserves_encoding(tmp_path, battletag_store, encoding):
    path = tmp_path / "linked.csv"
    header = "email,password,태그,메모"
    original = "\r\n".join([
        header,
        ' PLAYER@example.com ,demo,Old#1111,"메모, 하나"',
        "empty@example.com,demo,Keep#2222,다른 행",
        "",
    ]).encode(encoding)
    path.write_bytes(original)
    mapping = ColumnMapping(True, 0, 1, tags_col=2)
    result = write_battletags_to_spreadsheet(path, battletag_store, mapping)
    assert (result.updated_rows, result.target_col) == (1, 2)
    assert result.backup_path.parent == battletag_store.root / "spreadsheet_backups"
    assert result.backup_path.read_bytes() == original
    assert path.read_bytes() == "\r\n".join([
        header,
        ' PLAYER@example.com ,demo,테스트#12345,"메모, 하나"',
        "empty@example.com,demo,Keep#2222,다른 행",
        "",
    ]).encode(encoding)
    snapshot = path.read_bytes()
    assert write_battletags_to_spreadsheet(path, battletag_store, mapping).updated_rows == 0
    assert path.read_bytes() == snapshot


@pytest.mark.parametrize(("mapping", "header", "target"), [
    (ColumnMapping(True, 0, 1, tags_col=2, battletag_col=3), "태그,배틀태그", 3),
    (ColumnMapping(True, 0, 1, tags_col=2), "다른 이름,배틀태그", 2),
    *[(ColumnMapping(True, 0, 1), f"{name},memo", 2)
      for name in ("배틀태그", "Battle Tag", "태그", "tag", " TAGS ")],
])
def test_writeback_target_uses_mapping_precedence_and_recognized_headers(tmp_path, battletag_store, mapping, header, target):
    path = tmp_path / "linked.csv"
    path.write_text(f"email,password,{header}\nplayer@example.com,demo,Old#1111,Keep#2222\n", encoding="utf-8")
    result = write_battletags_to_spreadsheet(path, battletag_store, mapping)
    rows = load_spreadsheet(path).rows
    expected = ["player@example.com", "demo", "Old#1111", "Keep#2222"]
    expected[target] = "테스트#12345"
    assert (result.updated_rows, result.target_col) == (1, target)
    assert rows == [["email", "password", *header.split(",")], expected]


@pytest.mark.parametrize("mapping", [
    ColumnMapping(True, 0, 1), ColumnMapping(False, 0, 1),
    ColumnMapping(True, 0, 1, tags_col=3), ColumnMapping(True, 0, 1, battletag_col=3),
])
def test_writeback_requires_existing_column_and_leaves_original_untouched(tmp_path, battletag_store, mapping):
    path = tmp_path / "linked.csv"
    original = b"email,password,memo\nplayer@example.com,demo,keep\n"
    path.write_bytes(original)
    with pytest.raises(SpreadsheetError) as error:
        write_battletags_to_spreadsheet(path, battletag_store, mapping)
    assert str(error.value) == MISSING_BATTLETAG_COLUMN_MESSAGE
    assert path.read_bytes() == original
    assert not (battletag_store.root / "spreadsheet_backups").exists()


def test_csv_failed_atomic_replace_preserves_original_and_backup(tmp_path, battletag_store, monkeypatch):
    from bnet_switcher.core import spreadsheet_sync

    path = tmp_path / "linked.csv"
    original = b"email,password,tag\nplayer@example.com,demo,Old#1111\n"
    path.write_bytes(original)
    replace_file = spreadsheet_sync.os.replace

    def locked(source, destination):
        if destination == path:
            raise PermissionError("sharing violation")
        return replace_file(source, destination)

    monkeypatch.setattr(spreadsheet_sync.os, "replace", locked)
    with pytest.raises(SpreadsheetError) as error:
        write_battletags_to_spreadsheet(path, battletag_store, ColumnMapping(True, 0, 1))
    assert str(error.value) == FILE_LOCKED_MESSAGE
    assert path.read_bytes() == original
    backup, = (battletag_store.root / "spreadsheet_backups").glob("*.csv")
    assert backup.read_bytes() == original
    assert list(tmp_path.glob("*.csv")) == [path]


def test_writeback_keeps_ten_backups_without_removing_other_files(tmp_path, battletag_store):
    path = tmp_path / "linked.csv"
    path.write_bytes(b"email,password,tag\nplayer@example.com,demo,Old#1111\n")
    directory = battletag_store.root / "spreadsheet_backups"
    directory.mkdir()
    unrelated = directory / "manual-backup.csv"
    unrelated.write_bytes(b"keep")
    results = [write_battletags_to_spreadsheet(path, battletag_store, ColumnMapping(True, 0, 1))
               for _ in range(11)]
    assert not results[0].backup_path.exists()
    assert set(directory.glob("battletag-*.csv")) == {result.backup_path for result in results[1:]}
    assert unrelated.read_bytes() == b"keep"


def test_xlsx_writeback_preserves_formulas_formatting_and_other_sheets(tmp_path, battletag_store):
    path = tmp_path / "linked.xlsx"
    workbook = Workbook()
    workbook.active.title = "안내"
    workbook.active["A1"] = "leave this alone"
    accounts = workbook.create_sheet("계정")
    accounts.append(["email", "password", "태그", "formula"])
    accounts.append(["player@example.com", "demo", "Old#1111", "=SUM(1, 2)"])
    accounts.append(["empty@example.com", "demo", "Keep#2222", "=SUM(2, 3)"])
    accounts["C2"].font = Font(bold=True)
    workbook.save(path)
    workbook.close()
    original = path.read_bytes()

    result = write_battletags_to_spreadsheet(path, battletag_store, ColumnMapping(True, 0, 1, tags_col=2), "계정")
    assert (result.updated_rows, result.target_col) == (1, 2)
    assert result.backup_path.read_bytes() == original
    updated = load_workbook(path)
    try:
        assert updated.sheetnames == ["안내", "계정"]
        assert updated["안내"]["A1"].value == "leave this alone"
        assert updated["계정"].max_column == 4
        assert [cell.value for cell in updated["계정"][1]] == ["email", "password", "태그", "formula"]
        assert [cell.value for cell in updated["계정"][2]] == ["player@example.com", "demo", "테스트#12345", "=SUM(1, 2)"]
        assert [cell.value for cell in updated["계정"][3]] == ["empty@example.com", "demo", "Keep#2222", "=SUM(2, 3)"]
        assert updated["계정"]["C2"].font.bold
    finally:
        updated.close()


@pytest.mark.parametrize("failure", [None, "read-only", "save-locked"])
def test_hancell_writeback_uses_writable_password_open_and_updates_exact_cells(
    tmp_path, battletag_store, com_fixture, failure,
):
    path = tmp_path / "linked.cell"
    original = b"isolated mock workbook"
    path.write_bytes(original)
    calls, app = com_fixture
    workbook = calls.open.return_value
    workbook.ReadOnly = failure == "read-only"
    workbook.Save = calls.save
    sheet = workbook.Worksheets(2)
    sheet.UsedRange = SimpleNamespace(
        Row=3, Column=2, Value=(("email", "password", "태그"), ("player@example.com", "demo", "Old#1111"),
                                ("empty@example.com", "demo", "Keep#2222")),
    )
    cells = {(row, col): SimpleNamespace(Value=value)
             for row, values in enumerate(sheet.UsedRange.Value, start=3)
             for col, value in enumerate(values, start=2)}
    sheet.Cells = Mock(side_effect=lambda row, col: cells[row, col])
    mapping = ColumnMapping(True, 0, 1, tags_col=2)
    if failure == "save-locked":
        calls.save.side_effect = PermissionError("sharing violation")

    if failure is None:
        result = write_battletags_to_spreadsheet(
            path, battletag_store, mapping, "계정", "document password", calls.factory,
        )
        assert (result.updated_rows, result.target_col) == (1, 2)
        assert result.backup_path.read_bytes() == original
    else:
        with pytest.raises(SpreadsheetError) as error:
            write_battletags_to_spreadsheet(
                path, battletag_store, mapping, "계정", "document password", calls.factory,
            )
        assert str(error.value) == FILE_LOCKED_MESSAGE
    assert path.read_bytes() == original
    assert app.Visible is False and app.DisplayAlerts is False and app.AutomationSecurity == 3
    assert cells[3, 4].Value == "태그" and cells[5, 4].Value == "Keep#2222"
    assert len(cells) == 9
    if failure == "read-only":
        sheet.Cells.assert_not_called()
        assert cells[4, 4].Value == "Old#1111"
    else:
        sheet.Cells.assert_called_once_with(4, 4)
        assert cells[4, 4].Value == "테스트#12345"
    assert calls.mock_calls == [
        call.initialize(), call.factory("HCell.Application"),
        call.open(Filename=str(path), ReadOnly=False, Password="document password"),
        *([] if failure == "read-only" else [call.save()]),
        call.close(SaveChanges=False), call.quit(), call.uninitialize(),
    ]


def test_encrypted_xlsx_writeback_requires_com_for_original_password(
    encrypted_xlsx_path, battletag_store, com_fixture,
):
    calls, app = com_fixture
    calls.factory.side_effect = [RuntimeError("Hancell unavailable"), app]
    workbook = calls.open.return_value
    workbook.ReadOnly = False
    workbook.Save = calls.save
    sheet = workbook.Worksheets(2)
    sheet.UsedRange = SimpleNamespace(
        Row=1, Column=1, Value=(("email", "password", "태그"), ("player@example.com", "demo", "Old#1111")),
    )
    sheet.Cells = Mock(side_effect=lambda row, column: SimpleNamespace(Value=None))
    original = encrypted_xlsx_path.read_bytes()
    with pytest.raises(SpreadsheetOpenError):
        write_battletags_to_spreadsheet(encrypted_xlsx_path, battletag_store, ColumnMapping(True, 0, 1))
    result = write_battletags_to_spreadsheet(
        encrypted_xlsx_path, battletag_store, ColumnMapping(True, 0, 1), "계정", "문서 암호", calls.factory,
    )
    assert result.updated_rows == 1 and result.backup_path.read_bytes() == original
    calls.open.assert_called_once_with(
        Filename=str(encrypted_xlsx_path), ReadOnly=False, Password="문서 암호", UpdateLinks=0,
    )
    calls.save.assert_called_once_with()


def test_xls_falls_back_to_excel_when_hancell_is_missing(tmp_path, com_fixture, monkeypatch):
    import win32com.client

    path = tmp_path / "accounts.xls"
    path.touch()
    calls, app = com_fixture
    calls.factory.side_effect = [RuntimeError("Hancell unavailable"), app]
    monkeypatch.setattr(win32com.client, "DispatchEx", calls.factory)

    result = load_spreadsheet(path, "file password", "계정")
    assert result.selected_sheet == "계정"
    assert result.rows == [["sample@example.com", "1234"]]
    assert app.Visible is False and app.DisplayAlerts is False
    assert app.AutomationSecurity == 3
    assert calls.mock_calls == [
        call.initialize(), call.factory("HCell.Application"), call.factory("Excel.Application"),
        call.open(Filename=str(path), ReadOnly=True, Password="file password", UpdateLinks=0),
        call.close(SaveChanges=False), call.quit(), call.uninitialize(),
    ]


@pytest.mark.parametrize(("extension", "prog_ids", "guidance"), [
    (".cell", ["HCell.Application"], (
        "한셀(.cell) 파일을 열려면 한컴오피스 한셀이 설치되어 있어야 합니다. "
        "다른 PC에서는 .xlsx 또는 .csv로 저장해 사용해 주세요."
    )),
    (".xls", ["HCell.Application", "Excel.Application"], (
        ".xls 파일을 열려면 한컴오피스 한셀 또는 Microsoft Excel이 설치되어 있어야 합니다. "
        ".xlsx 또는 .csv로 저장해 사용해 주세요."
    )),
    (".ods", ["HCell.Application"], (
        ".ods 파일을 열려면 한컴오피스 한셀이 설치되어 있어야 합니다. "
        ".xlsx 또는 .csv로 저장해 사용해 주세요."
    )),
])
def test_com_formats_explain_required_office_application(tmp_path, com_fixture, extension, prog_ids, guidance):
    path = tmp_path / f"accounts{extension}"
    path.touch()
    calls, _ = com_fixture
    calls.factory.side_effect = RuntimeError("COM unavailable")

    with pytest.raises(SpreadsheetError) as error:
        load_spreadsheet(path, com_factory=calls.factory)
    assert str(error.value) == guidance
    assert calls.mock_calls == [call.initialize(), *(call.factory(prog_id) for prog_id in prog_ids), call.uninitialize()]


@pytest.mark.parametrize("failure", ["open", "sheet"])
@pytest.mark.parametrize("extension", [".cell", ".xls"])
def test_com_cleanup_on_failure(tmp_path, com_fixture, failure, extension):
    path = tmp_path / f"accounts{extension}"
    path.touch()
    calls, app = com_fixture
    if extension == ".xls":
        calls.factory.side_effect = [RuntimeError("Hancell unavailable"), app]
    if failure == "open":
        calls.open.side_effect = RuntimeError("sensitive COM details")
    error_type = SpreadsheetOpenError if failure == "open" else SpreadsheetError
    with pytest.raises(error_type) as error:
        load_spreadsheet(path, sheet_name="없는 시트", com_factory=calls.factory)
    assert "sensitive COM details" not in str(error.value)
    if failure == "sheet":
        calls.close.assert_called_once_with(SaveChanges=False)
    else:
        calls.close.assert_not_called()
    calls.quit.assert_called_once_with()
    calls.uninitialize.assert_called_once_with()


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication, QToolTip

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("QT_QPA_PLATFORM", "offscreen")
        # Native tooltips can abort during Qt shutdown on the offscreen platform.
        patch.setattr(QToolTip, "showText", lambda *_: None)
        yield QApplication.instance() or QApplication([])


def wait_for(qapp, predicate):
    from PySide6.QtCore import QCoreApplication, QEvent

    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert predicate(), "background spreadsheet operation did not finish"
    # processEvents() alone does not flush deleteLater() outside the Qt event loop.
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_spreadsheet_dialog_previews_background_csv_and_masks_password(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QLabel
    from bnet_switcher.ui import dialogs

    path = tmp_path / "accounts.csv"
    path.write_text("email,pw,btag\nsample@example.com,exact secret,Known#12345\n", encoding="utf-8")
    dialog = dialogs.SpreadsheetDialog(AccountStore(tmp_path / "store"))
    thread_ids = []

    def read(*args):
        thread_ids.append(threading.get_ident())
        return load_spreadsheet(*args)

    monkeypatch.setattr(dialogs, "load_spreadsheet", read)
    dialog.path.setText(str(path))
    assert not dialog.link.isEnabled()
    dialog.load_button.click()
    wait_for(qapp, lambda: dialog.preview_worker is None)
    assert thread_ids and thread_ids[0] != threading.get_ident()
    assert any("새 계정은 비밀번호가 있는 행만 가져옵니다." in label.text()
               for label in dialog.findChildren(QLabel))
    assert dialog.preview.item(0, 1).text() == "••••••"
    assert dialog.mappings["battletag"].currentData() == 2
    assert dialog.mappings["battletag"].itemText(0) == "(태그 열에 덮어쓰기 / 지정 안 함)"
    dialog.preview_password.setChecked(True)
    assert dialog.preview.item(0, 1).text() == "exact secret"
    dialog.mappings["password"].setCurrentIndex(0)
    assert not dialog.link.isEnabled()
    dialog.mappings["password"].setCurrentIndex(dialog.mappings["password"].findData(1))
    assert dialog.link.isEnabled()
    dialog.link.click()
    assert dialog.link_settings.spreadsheet_col_email == 0
    assert dialog.link_settings.spreadsheet_col_password == 1
    assert dialog.link_settings.spreadsheet_col_battletag == 2
    assert dialog.link_settings.spreadsheet_sheet == "CSV"
    dialog.close()


def test_spreadsheet_dialog_retries_encrypted_xlsx_preview(qapp, tmp_path, encrypted_xlsx_path):
    from bnet_switcher.ui.dialogs import SpreadsheetDialog

    dialog = SpreadsheetDialog(AccountStore(tmp_path / "store"))
    dialog.show()
    dialog.path.setText(str(encrypted_xlsx_path))
    dialog.load_button.click()
    wait_for(qapp, lambda: dialog.preview_worker is None)
    assert "문서 암호를 입력해 주세요" in dialog.feedback.text()
    assert dialog.password.hasFocus()
    assert not dialog.link.isEnabled()

    dialog.password.setText("문서 암호")
    dialog.load_button.click()
    wait_for(qapp, lambda: dialog.preview_worker is None)
    dialog.sheet.setCurrentText("계정")
    wait_for(qapp, lambda: dialog.preview_worker is None)
    assert dialog.preview.item(0, 0).text() == "sample@example.com"
    assert dialog.link.isEnabled()
    dialog.close()


def test_manual_refresh_retries_workbook_password(qapp, tmp_path, monkeypatch):
    from bnet_switcher.ui import main_window
    from bnet_switcher.core.spreadsheet_sync import SpreadsheetData

    store = AccountStore(tmp_path / "store")
    settings = store.load_settings()
    settings.spreadsheet_path = str(tmp_path / "accounts.cell")
    settings.spreadsheet_col_email = 0
    settings.spreadsheet_col_password = 1
    store.save_settings(settings)
    window = main_window.MainWindow(store)
    attempts = []

    def read(_path, password, _sheet):
        attempts.append(password)
        if not password:
            raise SpreadsheetOpenError("파일 암호를 확인해 주세요.")
        return SpreadsheetData(["계정"], "계정", [["Email", "PW"], ["sample@example.com", "stored"]])

    monkeypatch.setattr(main_window, "load_spreadsheet", read)
    monkeypatch.setattr(main_window.QInputDialog, "getText", lambda *_: ("entered password", True))
    assert window.refresh_spreadsheet_button.isEnabled()
    assert window.refresh_spreadsheet_button.toolTip() == "accounts.cell"
    window.refresh_spreadsheet_button.click()
    wait_for(qapp, lambda: window.worker is None)
    assert attempts == ["", "entered password"]
    assert window.message.text() == "동기화 완료: 신규 1개 추가, 기존 0개 업데이트, 0개 건너뜀"
    assert store.get_spreadsheet_password(store.load_settings()) is None
    window.close()


@pytest.mark.parametrize("blank", ["", " \t"])
def test_refresh_clears_password_from_sheet_and_hides_existing_account(qapp, tmp_path, monkeypatch, blank):
    from bnet_switcher.ui import main_window

    path = tmp_path / "accounts.csv"
    path.write_text(f"email,password\nplayer@example.com,{blank}\n", encoding="utf-8")
    store = AccountStore(tmp_path / "store")
    account = store.add_account(Account.create(
        "Player", "player@example.com", encrypted_password="encrypted", excluded=True, has_session=True,
    ))
    settings = store.load_settings()
    settings.spreadsheet_path = str(path)
    settings.spreadsheet_col_email = 0
    settings.spreadsheet_col_password = 1
    store.save_settings(settings)
    window = main_window.MainWindow(store)
    monkeypatch.setattr(window, "_sync_toast", lambda *_: None)
    try:
        assert window.table.rowCount() == 1
        window.refresh_spreadsheet_button.click()
        wait_for(qapp, lambda: window.worker is None)
        assert store.get_account(account.id) == replace(account, encrypted_password=None)
        assert window.table.rowCount() == 0
        assert "기존 1개 업데이트" in window.message.text()
    finally:
        window.close()


@pytest.mark.parametrize("extension", [".csv", ".xlsx"])
def test_startup_refresh_uses_linked_spreadsheet(qapp, tmp_path, xlsx_path, extension):
    from bnet_switcher.ui.main_window import MainWindow

    store = AccountStore(tmp_path / "store")
    settings = store.load_settings()
    if extension == ".xlsx":
        path = xlsx_path
        settings.spreadsheet_sheet = "계정"
    else:
        path = tmp_path / "accounts.csv"
        path.write_text("email,pw\nsample@example.com,secret\n", encoding="utf-8")
    settings.spreadsheet_path = str(path)
    settings.spreadsheet_col_email = 0
    settings.spreadsheet_col_password = 1
    settings.spreadsheet_auto_sync_on_start = True
    store.save_settings(settings)
    window = MainWindow(store)
    assert store.list_accounts() == []
    window.schedule_spreadsheet_sync()
    wait_for(qapp, lambda: window.worker is None and bool(store.list_accounts()))
    assert store.list_accounts()[0].email == "sample@example.com"
    window.close()


def test_manual_writeback_uses_mapped_headerless_tag_column(qapp, tmp_path, battletag_store):
    from bnet_switcher.ui.main_window import MainWindow

    path = tmp_path / "linked.csv"
    path.write_bytes(b"player@example.com,demo,Old#1111\n")
    window = MainWindow(battletag_store)
    try:
        assert not window.write_battletags_button.isEnabled()
        settings = battletag_store.load_settings()
        settings.spreadsheet_path = str(path)
        settings.spreadsheet_has_header = False
        settings.spreadsheet_col_email = 0
        settings.spreadsheet_col_password = 1
        settings.spreadsheet_col_tags = 2
        battletag_store.save_settings(settings)
        window.refresh()
        assert window.write_battletags_button.isEnabled()
        window.write_battletags_button.click()
        assert not window.write_battletags_button.isEnabled()
        wait_for(qapp, lambda: window.worker is None)
        assert window.message.text() == "파일 반영 완료 (1개 행 업데이트)"
        assert load_spreadsheet(path).rows == [["player@example.com", "demo", "테스트#12345"]]
        assert battletag_store.load_settings().spreadsheet_col_battletag == -1
        window.write_battletags_button.click()
        wait_for(qapp, lambda: window.worker is None)
        assert window.message.text() == "파일 반영 완료 (0개 행 업데이트)"
        account = battletag_store.list_accounts()[0]
        battletag_store.set_battletag(account.id, "")
        window.refresh_spreadsheet_button.click()
        wait_for(qapp, lambda: window.worker is None)
        assert battletag_store.get_account(account.id).battletag == "테스트#12345"
    finally:
        window.close()


def test_batch_checkbox_writes_only_new_extractions_and_reports_summary(qapp, tmp_path, monkeypatch, battletag_store):
    from bnet_switcher.core.auto_login import BattleTagBatchItem, BattleTagBatchResult
    from bnet_switcher.core.session_manager import SessionManager
    from bnet_switcher.ui.dialogs import BattleTagExtractDialog
    from bnet_switcher.ui.main_window import MainWindow

    unlinked = BattleTagExtractDialog(battletag_store)
    assert not unlinked.write_back.isEnabled() and not unlinked.write_back.isChecked()
    unlinked.close()
    path = tmp_path / "linked.csv"
    path.write_text("email,password,태그\nplayer@example.com,demo,Old#1111\nnew@example.com,demo,\n", encoding="utf-8")
    settings = battletag_store.load_settings()
    settings.spreadsheet_path = str(path)
    settings.spreadsheet_col_email = 0
    settings.spreadsheet_col_password = 1
    settings.spreadsheet_col_tags = 2
    battletag_store.save_settings(settings)
    account = battletag_store.add_account(Account.create("New", "new@example.com", encrypted_password="encrypted"))
    sessions = SessionManager(tmp_path / "roaming", tmp_path / "local", tmp_path / "data", registry_backend=object())
    window = MainWindow(battletag_store, sessions)
    summary = Mock()
    monkeypatch.setattr(window, "_show_battletag_summary", summary)

    def accept(dialog):
        assert dialog.write_back.isEnabled() and dialog.write_back.isChecked()
        return dialog.DialogCode.Accepted

    def extract(*_, **kwargs):
        new = battletag_store.set_battletag(account.id, "Fresh#98765")
        item = BattleTagBatchItem(new.id, new.email, new.nickname, "extracted", new.battletag, "저장됨")
        return True, "배틀태그 추출 완료", BattleTagBatchResult([item], False)

    monkeypatch.setattr(BattleTagExtractDialog, "exec", accept)
    monkeypatch.setattr(window.service, "extract_battletags_batch", extract)
    try:
        window.extract_battletags()
        wait_for(qapp, lambda: summary.called)
        assert summary.call_args.args[1] == "배틀태그 추출 완료\n파일 반영 완료 (1개 행 업데이트)"
        assert load_spreadsheet(path).rows == [
            ["email", "password", "태그"],
            ["player@example.com", "demo", "Old#1111"], ["new@example.com", "demo", "Fresh#98765"],
        ]
    finally:
        window.close()


def test_manual_writeback_prompts_for_unsaved_document_password(qapp, tmp_path, monkeypatch, battletag_store):
    from bnet_switcher.core.spreadsheet_sync import WriteBackResult
    from bnet_switcher.ui import main_window

    path = tmp_path / "linked.cell"
    settings = battletag_store.load_settings()
    settings.spreadsheet_path = str(path)
    settings.spreadsheet_col_email = 0
    settings.spreadsheet_col_password = 1
    battletag_store.save_settings(settings)
    attempts = []

    def write(_path, _store, _mapping, _sheet, password, **_options):
        attempts.append(password)
        if not password:
            raise SpreadsheetOpenError("문서 암호를 입력해 주세요.")
        return WriteBackResult(1, 2, tmp_path / "backup.cell")

    monkeypatch.setattr(main_window, "write_battletags_to_spreadsheet", write)
    monkeypatch.setattr(main_window.QInputDialog, "getText", lambda *_: ("document password", True))
    window = main_window.MainWindow(battletag_store)
    try:
        window.write_battletags_button.click()
        wait_for(qapp, lambda: window.worker is None)
        assert attempts == ["", "document password"]
        assert window.message.text() == "파일 반영 완료 (1개 행 업데이트)"
        assert battletag_store.get_spreadsheet_password(battletag_store.load_settings()) is None
    finally:
        window.close()
