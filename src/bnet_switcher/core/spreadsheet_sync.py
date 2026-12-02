"""Import linked spreadsheets and write accounts and BattleTags back to them."""

import codecs
import csv
import gc
import io
import os
import re
import shutil
import tempfile
import warnings
from collections import Counter
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from stat import S_IWRITE

import msoffcrypto
from openpyxl import load_workbook

from .auto_login import BATTLETAG_PATTERN
from .models import Account, AppSettings
from .store import AccountStore, default_data_dir


OOXML_EXTENSIONS = {".xlsx", ".xlsm"}
WORKBOOK_EXTENSIONS = OOXML_EXTENSIONS | {".cell", ".xls", ".ods"}
FILE_LOCKED_MESSAGE = "원본 파일이 한셀/엑셀에서 열려 있어 저장할 수 없습니다. 파일을 닫은 뒤 다시 시도해 주세요."
MISSING_BATTLETAG_COLUMN_MESSAGE = (
    "배틀태그를 덮어쓸 기존 열(배틀태그 또는 태그 열)을 찾을 수 없습니다. 스프레드시트 연결에서 열을 지정해 주세요."
)


class SpreadsheetError(RuntimeError):
    """A spreadsheet error with a message safe to display."""


class SpreadsheetOpenError(SpreadsheetError):
    """The document could not be opened and a password may be needed."""


@dataclass
class SpreadsheetData:
    sheet_names: list[str]
    selected_sheet: str
    rows: list[list[str]] = field(repr=False)


@dataclass(frozen=True)
class ColumnMapping:
    has_header: bool
    email_col: int
    password_col: int
    nickname_col: int = -1
    tags_col: int = -1
    memo_col: int = -1
    battletag_col: int = -1

    @classmethod
    def from_settings(cls, settings: AppSettings):
        return cls(
            settings.spreadsheet_has_header, settings.spreadsheet_col_email,
            settings.spreadsheet_col_password, settings.spreadsheet_col_nickname,
            settings.spreadsheet_col_tags, settings.spreadsheet_col_memo,
            settings.spreadsheet_col_battletag,
        )

    def validate(self, require_password: bool = True):
        if self.email_col < 0:
            raise SpreadsheetError("이메일/아이디 열을 선택해 주세요.")
        if require_password and self.password_col < 0:
            raise SpreadsheetError("비밀번호 열을 선택해 주세요.")
        if self.password_col >= 0 and self.password_col in (
            self.email_col, self.nickname_col, self.tags_col, self.memo_col, self.battletag_col,
        ):
            raise SpreadsheetError("비밀번호 열은 다른 항목과 중복해서 사용할 수 없습니다.")
        if self.battletag_col >= 0 and self.battletag_col in (self.email_col, self.nickname_col, self.tags_col, self.memo_col):
            raise SpreadsheetError("배틀태그 열은 다른 항목과 중복해서 사용할 수 없습니다.")


@dataclass(frozen=True)
class SyncResult:
    added: int
    updated: int
    skipped: int
    total_rows: int


@dataclass(frozen=True)
class WriteBackResult:
    updated_rows: int
    target_col: int
    backup_path: Path


def normalize_rows(value, *, trim=True) -> list[list[str]]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        value = [[value]]
    rows = []
    for row in value:
        if not isinstance(row, (list, tuple)):
            row = [row]
        cells = []
        for cell in row:
            if cell is None:
                cells.append("")
            elif isinstance(cell, float) and cell.is_integer():
                cells.append(str(int(cell)))
            else:
                cells.append(str(cell))
        rows.append(cells)
    while trim and rows and not any(cell.strip() for cell in rows[-1]):
        rows.pop()
    return rows


def _csv_rows(path: Path, *, writable=False):
    try:
        content = path.read_bytes()
    except OSError as exc:
        if writable and _file_is_locked(exc):
            raise SpreadsheetError(FILE_LOCKED_MESSAGE) from None
        raise SpreadsheetError("CSV 파일을 읽을 수 없습니다.") from None
    utf8 = "utf-8-sig" if content.startswith(codecs.BOM_UTF8) else "utf-8"
    for encoding in (utf8, "euc-kr", "cp949"):
        try:
            text = content.decode(encoding)
        except UnicodeDecodeError:
            continue
        try:
            rows = list(csv.reader(io.StringIO(text, newline=""), strict=True))
        except csv.Error:
            raise SpreadsheetError("CSV 형식이 올바르지 않습니다.") from None
        separator = re.search(r"\r\n|\r|\n", text)
        return rows, encoding, separator.group() if separator else "\n", text.endswith(("\r", "\n"))
    raise SpreadsheetError("CSV 파일을 UTF-8 또는 한국어 인코딩으로 읽을 수 없습니다.")


def _read_csv(path: Path) -> SpreadsheetData:
    rows, _, _, _ = _csv_rows(path)
    return SpreadsheetData(["CSV"], "CSV", normalize_rows(rows))


def _select_sheet(names: list[str], sheet_name: str) -> str:
    if not names:
        raise SpreadsheetError("파일에 읽을 수 있는 시트가 없습니다.")
    selected = sheet_name or names[0]
    if selected not in names:
        raise SpreadsheetError("연결된 시트를 찾을 수 없습니다. 연결 설정에서 시트를 다시 선택해 주세요.")
    return selected


def _read_ooxml_workbook(path: Path, password: str, sheet_name: str) -> SpreadsheetData:
    try:
        with io.BytesIO(path.read_bytes()) as source, io.BytesIO() as decrypted:
            office_file = msoffcrypto.OfficeFile(source)
            workbook_stream = source
            if office_file.is_encrypted():
                if not password:
                    raise SpreadsheetOpenError("파일에 암호가 걸려 있습니다. 문서 암호를 입력해 주세요.")
                try:
                    office_file.load_key(password=password, verify_password=True)
                    office_file.decrypt(decrypted)
                except Exception:
                    raise SpreadsheetOpenError("파일 암호가 올바르지 않습니다. 암호를 다시 확인해 주세요.") from None
                workbook_stream = decrypted

            workbook_stream.seek(0)
            workbook = load_workbook(workbook_stream, read_only=True, data_only=True)
            try:
                names = workbook.sheetnames
                selected = _select_sheet(names, sheet_name)
                rows = list(workbook[selected].iter_rows(values_only=True))
                return SpreadsheetData(names, selected, normalize_rows(rows))
            finally:
                workbook.close()
    except SpreadsheetError:
        raise
    except Exception:
        raise SpreadsheetError("엑셀 파일을 읽을 수 없습니다. 파일 경로와 형식을 확인해 주세요.") from None


def load_spreadsheet(
    path: str | Path, password: str = "", sheet_name: str = "", com_factory=None,
) -> SpreadsheetData:
    path = Path(path).expanduser().absolute()
    if not path.is_file():
        raise SpreadsheetError("연결할 파일을 찾을 수 없습니다. 파일 경로를 확인해 주세요.")
    extension = path.suffix.casefold()
    if extension == ".csv":
        return _read_csv(path)
    if extension in OOXML_EXTENSIONS:
        return _read_ooxml_workbook(path, password, sheet_name)
    if extension not in WORKBOOK_EXTENSIONS:
        raise SpreadsheetError("지원하지 않는 스프레드시트 형식입니다.")
    return _read_com_workbook(path, password, sheet_name, com_factory)


def _read_com_workbook(path: Path, password: str, sheet_name: str, com_factory) -> SpreadsheetData:
    with _com_sheet(path, password, sheet_name, com_factory) as (_, worksheet, names, selected):
        try:
            return SpreadsheetData(names, selected, normalize_rows(worksheet.UsedRange.Value))
        except Exception:
            raise SpreadsheetError("스프레드시트의 데이터를 읽을 수 없습니다.") from None


def _file_is_locked(exc):
    if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33):
        return True
    return any(fragment in str(exc).casefold() for fragment in (
        "sharing violation", "permission denied", "access denied", "read-only", "locked",
        "읽기 전용", "공유 위반", "액세스가 거부", "열려 있어", "사용 중",
    ))


@contextmanager
def _com_sheet(path, password, sheet_name, com_factory, *, writable=False):
    extension = path.suffix.casefold()
    if extension == ".cell":
        unavailable = (
            "한셀(.cell) 파일을 열려면 한컴오피스 한셀이 설치되어 있어야 합니다. "
            "다른 PC에서는 .xlsx 또는 .csv로 저장해 사용해 주세요."
        )
    elif extension == ".xls":
        unavailable = (
            ".xls 파일을 열려면 한컴오피스 한셀 또는 Microsoft Excel이 설치되어 있어야 합니다. "
            ".xlsx 또는 .csv로 저장해 사용해 주세요."
        )
    elif extension == ".ods":
        unavailable = (
            ".ods 파일을 열려면 한컴오피스 한셀이 설치되어 있어야 합니다. "
            ".xlsx 또는 .csv로 저장해 사용해 주세요."
        )
    else:
        unavailable = "암호가 설정된 엑셀 파일에 저장하려면 한셀 또는 Microsoft Excel이 설치되어 있어야 합니다."
    try:
        import pythoncom
        from win32com.client import DispatchEx

        pythoncom.CoInitialize()
    except Exception:
        raise SpreadsheetError(unavailable) from None

    app = workbook = worksheet = worksheets = None
    try:
        dispatch = com_factory or DispatchEx
        prog_ids = ["HCell.Application"]
        if extension == ".xls" or extension in OOXML_EXTENSIONS:
            prog_ids.append("Excel.Application")
        for prog_id in prog_ids:
            try:
                app = dispatch(prog_id)
            except Exception:
                continue
            break
        else:
            raise SpreadsheetError(unavailable)

        try:
            app.Visible = False
            if prog_id == "Excel.Application":
                app.DisplayAlerts = False
                app.AutomationSecurity = 3
            else:
                with suppress(Exception):
                    app.DisplayAlerts = False
                with suppress(Exception):
                    app.AutomationSecurity = 3  # Disable macros when supported by Hancell.
        except Exception:
            raise SpreadsheetError("스프레드시트의 보안 설정을 적용할 수 없습니다.") from None
        try:
            options = {"UpdateLinks": 0} if prog_id == "Excel.Application" else {}
            workbook = app.Workbooks.Open(
                Filename=str(path), ReadOnly=not writable, Password=password or "", **options,
            )
        except Exception as exc:
            if writable and _file_is_locked(exc):
                raise SpreadsheetError(FILE_LOCKED_MESSAGE) from None
            raise SpreadsheetOpenError("파일을 열 수 없습니다. 파일 암호와 형식을 확인해 주세요.") from None

        if writable and bool(workbook.ReadOnly):
            raise SpreadsheetError(FILE_LOCKED_MESSAGE)
        try:
            worksheets = workbook.Worksheets
            names = [str(worksheets(index).Name) for index in range(1, worksheets.Count + 1)]
            selected = _select_sheet(names, sheet_name)
            worksheet = worksheets(names.index(selected) + 1)
        except SpreadsheetError:
            raise
        except Exception:
            raise SpreadsheetError("스프레드시트의 데이터를 읽을 수 없습니다.") from None
        yield workbook, worksheet, names, selected
    finally:
        if workbook is not None:
            with suppress(Exception):
                workbook.Close(SaveChanges=False)
        worksheet = worksheets = workbook = None
        if app is not None:
            with suppress(Exception):
                app.Quit()
        app = None
        try:
            gc.collect()
        finally:
            pythoncom.CoUninitialize()


HEADER_WORDS = {
    "email_col": {"이메일", "아이디", "계정", "이메일주소", "계정이메일", "email", "emailaddress", "id", "account", "loginemail"},
    "password_col": {"비밀번호", "비번", "패스워드", "암호", "password", "pw", "pwd"},
    "nickname_col": {"별명", "닉네임", "이름", "nickname", "name"},
    "tags_col": {"태그", "그룹", "게임", "tag", "tags", "group", "game"},
    "memo_col": {"메모", "비고", "설명", "memo", "note", "notes", "description"},
    "battletag_col": {"배틀태그", "battletag", "btag", "태그번호"},
}


def _header_key(value):
    return re.sub(r"[\s_\-]+", "", value.casefold())


def cell_text(row: list[str], index: int) -> str:
    return row[index] if 0 <= index < len(row) else ""


def detect_columns(rows: list[list[str]]) -> ColumnMapping:
    if not rows:
        return ColumnMapping(False, -1, -1)
    header_columns = {}
    for index, cell in enumerate(rows[0]):
        key = _header_key(cell)
        for field_name, aliases in HEADER_WORDS.items():
            if key in aliases:
                header_columns.setdefault(field_name, index)
    if header_columns and not any("@" in cell for cell in rows[0]):
        columns = {name: header_columns.get(name, -1) for name in HEADER_WORDS}
        return ColumnMapping(True, **columns)

    emails = Counter(
        index for row in rows for index, cell in enumerate(row) if "@" in cell
    )
    if not emails:
        return ColumnMapping(False, -1, -1)
    email_col = max(emails, key=lambda index: (emails[index], -index))
    width = max(map(len, rows))
    password_col = next(
        (index for index in range(email_col + 1, width)
         if any(cell_text(row, index).strip() for row in rows)), -1,
    )
    return ColumnMapping(False, email_col, password_col)


def sync_accounts_from_rows(
    store: AccountStore, rows: list[list[str]], mapping: ColumnMapping,
    update_existing: bool = True, skip_without_password: bool = True,
) -> SyncResult:
    mapping.validate(require_password=False)
    data_rows = rows[1:] if mapping.has_header else rows
    accounts = store.list_accounts()
    by_email = {account.email.casefold(): account for account in accounts}
    seen = set()
    pending_password_clears = set()
    added = updated = 0
    for row in data_rows:
        email = cell_text(row, mapping.email_col).strip()
        key = email.casefold()
        if "@" not in email or key in seen:
            continue
        current = by_email.get(key)
        password = cell_text(row, mapping.password_col)
        if not password.strip():
            password = ""
            if skip_without_password:
                if current and update_existing and mapping.password_col >= 0:
                    pending_password_clears.add(key)
                continue
        seen.add(key)
        tag_text = cell_text(row, mapping.tags_col).strip()
        tags = [tag.strip() for tag in re.split(r"[,/]", tag_text) if tag.strip()]
        battletag = cell_text(row, mapping.battletag_col).strip()
        if mapping.battletag_col < 0 and len(tags) == 1:
            match = BATTLETAG_PATTERN.fullmatch(tag_text)
            if match:
                battletag = "#".join(match.groups())
                tags = []
        if current and not update_existing:
            if not current.battletag and battletag and mapping.battletag_col < 0:
                current.battletag = battletag
                updated += 1
            continue
        nickname = cell_text(row, mapping.nickname_col).strip()
        memo = cell_text(row, mapping.memo_col).strip()
        if current is None:
            account = Account.create(
                nickname or email.split("@", 1)[0], email,
                encrypted_password=store.encrypt_password(password), tags=tags, memo=memo, battletag=battletag,
            )
            accounts.append(account)
            added += 1
        else:
            before = current.to_dict()
            if password:
                try:
                    old_password = store.get_password(current)
                except (RuntimeError, ValueError):
                    old_password = None
                if password != old_password:
                    current.encrypted_password = store.encrypt_password(password)
            elif mapping.password_col >= 0:
                current.encrypted_password = None
            if nickname:
                current.nickname = nickname
            if tags:
                current.tags = tags
            if memo:
                current.memo = memo
            if battletag:
                current.battletag = battletag
            if current.to_dict() != before:
                updated += 1
    # A duplicate row with a supplied password takes precedence over a blank row.
    for key in pending_password_clears - seen:
        current = by_email[key]
        if current.encrypted_password is not None:
            current.encrypted_password = None
            updated += 1
    if added or updated:
        store.save_all(accounts)
    return SyncResult(added, updated, len(data_rows) - added - updated, len(data_rows))


def _source_stamp(path):
    stat = path.stat()
    if not stat.st_mode & S_IWRITE:
        raise SpreadsheetError(FILE_LOCKED_MESSAGE)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _check_source(path, stamp):
    if _source_stamp(path) != stamp:
        raise SpreadsheetError("작업 중 원본 파일이 변경되었습니다. 다시 시도해 주세요.")


def _spreadsheet_backups(directory):
    return sorted(
        (entry for entry in directory.glob("battletag-*")
         if entry.is_file() and re.fullmatch(r"battletag-\d{8}T\d{12}Z-.+", entry.name)),
        reverse=True,
    )


def _backup_spreadsheet(path, directory, stamp):
    try:
        directory.mkdir(parents=True, exist_ok=True)
        _check_source(path, stamp)
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
        try:
            try:
                shutil.copy2(path, temporary)
            except OSError as exc:
                if exc.filename == str(path) and _file_is_locked(exc):
                    raise SpreadsheetError(FILE_LOCKED_MESSAGE) from None
                raise
            _check_source(path, stamp)
            timestamp = datetime.now(timezone.utc)
            backups = _spreadsheet_backups(directory)
            if backups:
                previous_stamp = backups[0].name.split("-", 2)[1]
                with suppress(ValueError, OverflowError):
                    latest = datetime.strptime(previous_stamp, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc)
                    timestamp = max(timestamp, latest + timedelta(microseconds=1))
            while True:
                backup = directory / f"battletag-{timestamp:%Y%m%dT%H%M%S%fZ}-{path.name}"
                try:
                    # Publish a complete backup without replacing one with the same timestamp.
                    os.link(temporary, backup)
                    break
                except FileExistsError:
                    timestamp += timedelta(microseconds=1)
        finally:
            temporary.unlink(missing_ok=True)
    except OSError:
        raise SpreadsheetError("원본 파일의 백업을 만들 수 없습니다. 저장이 취소되었습니다.") from None
    for expired in _spreadsheet_backups(directory)[10:]:
        with suppress(OSError):
            expired.unlink()
    return backup


def _save_replacement(path, stamp, save):
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as file:
        temporary = Path(file.name)
    try:
        save(temporary)
        shutil.copymode(path, temporary)
        _check_source(path, stamp)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _writeback_plan(rows, mapping, tags, width=0):
    column = mapping.battletag_col if mapping.battletag_col >= 0 else mapping.tags_col
    if column < 0 and mapping.has_header and rows:
        column = next((index for index, value in enumerate(rows[0])
                       if _header_key(value) in {"배틀태그", "battletag", "태그", "tag", "tags"}), -1)
    if not 0 <= column < max(width, max(map(len, rows), default=0)):
        raise SpreadsheetError(MISSING_BATTLETAG_COLUMN_MESSAGE)
    if column in (mapping.email_col, mapping.password_col):
        raise SpreadsheetError("배틀태그 열이 이메일 또는 비밀번호 열과 겹칩니다. 연결 설정을 확인해 주세요.")
    updates = []
    for index in range(int(mapping.has_header), len(rows)):
        row = rows[index]
        tag = tags.get(cell_text(row, mapping.email_col).strip().casefold())
        if tag and cell_text(row, column) != tag:
            if tag.startswith(("=", "+", "-", "@")):
                raise SpreadsheetError("수식으로 해석될 수 있는 배틀태그가 있어 저장이 취소되었습니다.")
            updates.append((index, tag))
    return column, updates


def _write_csv_rows(path, rows, encoding, newline, trailing_newline):
    with path.open("w", encoding=encoding, newline="") as output:
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        for index, row in enumerate(rows):
            writer.writerow(row)
            output.write(buffer.getvalue()[:-2])
            if index < len(rows) - 1 or trailing_newline:
                output.write(newline)
            buffer.seek(0)
            buffer.truncate()


def _encrypted_workbook(path, password):
    try:
        with path.open("rb") as stream:
            office_file = msoffcrypto.OfficeFile(stream)
            if not office_file.is_encrypted():
                return False
            if not password:
                raise SpreadsheetOpenError("파일에 암호가 걸려 있습니다. 문서 암호를 입력해 주세요.")
            try:
                office_file.load_key(password=password, verify_password=True)
            except Exception:
                raise SpreadsheetOpenError("파일 암호가 올바르지 않습니다. 암호를 다시 확인해 주세요.") from None
            return True
    except (SpreadsheetError, OSError):
        raise
    except Exception:
        raise SpreadsheetError("엑셀 파일을 읽을 수 없습니다. 파일 경로와 형식을 확인해 주세요.") from None


@contextmanager
def _writable_ooxml_sheet(path, sheet_name):
    with warnings.catch_warnings(record=True) as workbook_warnings:
        warnings.simplefilter("always", UserWarning)
        workbook = load_workbook(path, keep_vba=path.suffix.casefold() == ".xlsm", rich_text=True)
    try:
        if any("will be removed" in str(item.message) or "will be lost" in str(item.message)
               for item in workbook_warnings):
            raise SpreadsheetError("엑셀 파일에 보존할 수 없는 기능이 있어 저장이 취소되었습니다.")
        yield workbook, workbook[_select_sheet(workbook.sheetnames, sheet_name)]
    finally:
        workbook.close()


def _last_populated_row(rows):
    return next((index for index in range(len(rows) - 1, -1, -1)
                 if any(cell is not None and cell != "" for cell in rows[index])), -1)


def _account_upsert_plan(rows, mapping, account, password, formulas=()):
    email = account.email.strip().casefold()
    first_data_row = int(mapping.has_header)
    index = next((i for i in range(first_data_row, len(rows))
                  if str(cell_text(rows[i], mapping.email_col) or "").strip().casefold() == email), None)
    append = index is None
    if append:
        index = max(first_data_row, _last_populated_row(rows) + 1, _last_populated_row(formulas) + 1)

    tags = ", ".join(account.tags)
    if mapping.battletag_col < 0 and not tags:
        tags = account.battletag
    values = [
        (mapping.email_col, account.email),
        (mapping.password_col, password),
        (mapping.nickname_col, account.nickname),
    ]
    if account.battletag:
        values.append((mapping.battletag_col, account.battletag))
    if append or tags:
        values.append((mapping.tags_col, tags))
    if account.memo:
        values.append((mapping.memo_col, account.memo))
    return index, [(column, value) for column, value in values if column >= 0]


def _set_com_text(cell, value):
    original_format = getattr(cell, "NumberFormat", None)
    if original_format is not None:
        cell.NumberFormat = "@"
    try:
        cell.Value = "'" + value if original_format is None and value.startswith(("=", "+", "-", "@")) else value
        if value and cell.Value != value:
            # Some versions treat a leading apostrophe as a text marker.
            cell.Value = "'" + value
            if cell.Value != value:
                raise SpreadsheetError("연결된 파일에 입력한 텍스트를 그대로 저장할 수 없습니다.")
    finally:
        if original_format is not None:
            cell.NumberFormat = original_format


def upsert_account_to_spreadsheet(
    path: str | Path, account: Account, password: str, mapping: ColumnMapping, sheet_name: str = "",
    doc_password: str = "", com_factory=None,
) -> WriteBackResult:
    """Update the matching account row or append a row after backing up the source."""
    mapping.validate()
    columns = [column for column in (
        mapping.email_col, mapping.password_col, mapping.nickname_col, mapping.battletag_col,
        mapping.tags_col, mapping.memo_col,
    ) if column >= 0]
    if len(set(columns)) != len(columns):
        raise SpreadsheetError("계정 정보 열이 겹칩니다. 연결 설정에서 서로 다른 열을 선택해 주세요.")
    try:
        path = Path(path).expanduser().resolve()
        if not path.is_file():
            raise SpreadsheetError("연결할 파일을 찾을 수 없습니다. 파일 경로를 확인해 주세요.")
        extension = path.suffix.casefold()
        if extension != ".csv" and extension not in WORKBOOK_EXTENSIONS:
            raise SpreadsheetError("지원하지 않는 스프레드시트 형식입니다.")

        stamp = _source_stamp(path)
        backup_dir = default_data_dir() / "spreadsheet_backups"
        if extension == ".csv":
            rows, encoding, newline, trailing = _csv_rows(path, writable=True)
            index, values = _account_upsert_plan(rows, mapping, account, password)
            rows.extend([] for _ in range(index + 1 - len(rows)))
            row = rows[index]
            row.extend([""] * (max(column for column, _ in values) + 1 - len(row)))
            for column, value in values:
                row[column] = value
            backup = _backup_spreadsheet(path, backup_dir, stamp)
            _save_replacement(path, stamp, lambda target: _write_csv_rows(target, rows, encoding, newline, trailing))
        elif extension in OOXML_EXTENSIONS and not _encrypted_workbook(path, doc_password):
            with _writable_ooxml_sheet(path, sheet_name) as (workbook, sheet):
                rows = list(sheet.iter_rows(values_only=True))
                index, values = _account_upsert_plan(rows, mapping, account, password)
                backup = _backup_spreadsheet(path, backup_dir, stamp)
                for column, value in values:
                    cell = sheet.cell(index + 1, column + 1)
                    cell.value = value
                    cell.data_type = "s"
                    if cell.value != value:
                        raise SpreadsheetError("연결된 파일에 입력한 텍스트를 그대로 저장할 수 없습니다.")
                _save_replacement(path, stamp, workbook.save)
        else:
            with _com_sheet(path, doc_password, sheet_name, com_factory, writable=True) as (workbook, sheet, _, _):
                used = sheet.UsedRange
                rows = normalize_rows(used.Value, trim=False)
                formulas = []
                with suppress(Exception):
                    formulas = normalize_rows(used.Formula, trim=False)
                first_row, first_col = used.Row, used.Column
                index, values = _account_upsert_plan(rows, mapping, account, password, formulas)
                backup = _backup_spreadsheet(path, backup_dir, stamp)
                for column, value in values:
                    _set_com_text(sheet.Cells(first_row + index, first_col + column), value)
                _check_source(path, stamp)
                workbook.Save()
        return WriteBackResult(1, mapping.email_col, backup)
    except SpreadsheetError:
        raise
    except UnicodeEncodeError:
        raise SpreadsheetError("원본 CSV 인코딩으로 저장할 수 없는 계정 정보가 있습니다.") from None
    except Exception as exc:
        if _file_is_locked(exc):
            raise SpreadsheetError(FILE_LOCKED_MESSAGE) from None
        raise SpreadsheetError("계정을 연결된 파일에 저장하지 못했습니다. 원본 파일을 확인해 주세요.") from None


def write_battletags_to_spreadsheet(
    path: str | Path, store: AccountStore, mapping: ColumnMapping, sheet_name: str = "",
    password: str = "", com_factory=None, *, account_ids: set[str] | None = None,
) -> WriteBackResult:
    """Overwrite BattleTags in an existing column after backing up the source."""
    path = Path(path).expanduser().resolve()
    mapping.validate(require_password=False)
    if not path.is_file():
        raise SpreadsheetError("연결할 파일을 찾을 수 없습니다. 파일 경로를 확인해 주세요.")
    extension = path.suffix.casefold()
    if extension != ".csv" and extension not in WORKBOOK_EXTENSIONS:
        raise SpreadsheetError("지원하지 않는 스프레드시트 형식입니다.")
    tags = {
        account.email.strip().casefold(): account.battletag.strip()
        for account in store.list_accounts()
        if account.battletag.strip() and (account_ids is None or account.id in account_ids)
    }
    try:
        stamp = _source_stamp(path)
        backup_dir = store.root / "spreadsheet_backups"
        if extension == ".csv":
            rows, encoding, newline, trailing = _csv_rows(path, writable=True)
            column, updates = _writeback_plan(rows, mapping, tags)
            backup = _backup_spreadsheet(path, backup_dir, stamp)
            if updates:
                for index, tag in updates:
                    row = rows[index]
                    row.extend([""] * (column + 1 - len(row)))
                    row[column] = tag
                _save_replacement(path, stamp, lambda target: _write_csv_rows(target, rows, encoding, newline, trailing))
        elif extension in OOXML_EXTENSIONS and not _encrypted_workbook(path, password):
            with _writable_ooxml_sheet(path, sheet_name) as (workbook, sheet):
                rows = normalize_rows(list(sheet.iter_rows(values_only=True)))
                column, updates = _writeback_plan(rows, mapping, tags, sheet.max_column)
                backup = _backup_spreadsheet(path, backup_dir, stamp)
                if updates:
                    for index, tag in updates:
                        sheet.cell(index + 1, column + 1, tag)
                    _save_replacement(path, stamp, workbook.save)
        else:
            with _com_sheet(path, password, sheet_name, com_factory, writable=True) as (workbook, sheet, _, _):
                used = sheet.UsedRange
                rows = normalize_rows(used.Value)
                column, updates = _writeback_plan(rows, mapping, tags)
                backup = _backup_spreadsheet(path, backup_dir, stamp)
                if updates:
                    first_row, first_col = used.Row, used.Column
                    for index, tag in updates:
                        sheet.Cells(first_row + index, first_col + column).Value = tag
                    _check_source(path, stamp)
                    try:
                        workbook.Save()
                    except Exception as exc:
                        if _file_is_locked(exc):
                            raise SpreadsheetError(FILE_LOCKED_MESSAGE) from None
                        raise
        return WriteBackResult(len(updates), column, backup)
    except SpreadsheetError:
        raise
    except UnicodeEncodeError:
        raise SpreadsheetError("원본 CSV 인코딩으로 저장할 수 없는 배틀태그가 있습니다.") from None
    except Exception as exc:
        if _file_is_locked(exc):
            raise SpreadsheetError(FILE_LOCKED_MESSAGE) from None
        raise SpreadsheetError("배틀태그를 파일에 저장하지 못했습니다. 원본 백업을 확인해 주세요.") from None
