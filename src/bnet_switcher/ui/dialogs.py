import os
from dataclasses import fields, replace
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, QThread, Qt
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QFormLayout, QLineEdit, QTextEdit, QCheckBox,
                               QHBoxLayout, QPushButton, QMessageBox, QFileDialog, QSpinBox, QLabel,
                               QComboBox, QTableWidget, QTableWidgetItem, QAbstractItemView, QHeaderView,
                               QRadioButton, QListWidget, QListWidgetItem)
from bnet_switcher.core.auto_login import EXCLUDED_ACCOUNT_MESSAGE, parse_battletag
from bnet_switcher.core.models import Account, AppSettings
from bnet_switcher.core.bnet_paths import detect_install_dir
from bnet_switcher.core.spreadsheet_sync import (
    ColumnMapping, SpreadsheetError, SpreadsheetOpenError, cell_text, detect_columns, load_spreadsheet,
)


class AccountDialog(QDialog):
    def __init__(self, account=None, parent=None, *, has_linked_spreadsheet=False):
        super().__init__(parent)
        self.account = account
        self.setWindowTitle("계정 수정" if account else "계정 추가")
        self.resize(460, 440)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.nickname = QLineEdit(account.nickname if account else "")
        self.battletag = QLineEdit(account.battletag if account else "")
        self.battletag.setPlaceholderText("선택 사항 (이름#12345)")
        self.email = QLineEdit(account.email if account else "")
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.password.setPlaceholderText("변경할 경우에만 입력" if account else "")
        self.show_password = QCheckBox("비밀번호 표시")
        self.show_password.toggled.connect(lambda checked: self.password.setEchoMode(QLineEdit.Normal if checked else QLineEdit.Password))
        self.clear_password = QCheckBox("저장된 비밀번호 삭제 (계정이 목록에서 숨겨짐)")
        self.clear_password.setVisible(bool(account))
        self.clear_password.toggled.connect(self.password.setDisabled)
        self.tags = QLineEdit(", ".join(account.tags) if account else "")
        self.memo = QTextEdit(account.memo if account else "")
        self.favorite = QCheckBox("즐겨찾기")
        self.favorite.setChecked(account.favorite if account else False)
        self.excluded = QCheckBox("배틀태그 추출 / 자동 로그인에서 제외")
        self.excluded.setChecked(account.excluded if account else False)
        form.addRow("별명", self.nickname)
        form.addRow("배틀태그", self.battletag)
        form.addRow("이메일", self.email)
        form.addRow("비밀번호", self.password)
        form.addRow("", self.show_password)
        form.addRow("", self.clear_password)
        form.addRow("태그 (쉼표 구분)", self.tags)
        form.addRow("메모", self.memo)
        form.addRow("", self.favorite)
        form.addRow("", self.excluded)
        self.write_to_spreadsheet = None
        if account is None and has_linked_spreadsheet:
            self.write_to_spreadsheet = QCheckBox("연결된 파일(.cell/엑셀)에도 함께 추가")
            self.write_to_spreadsheet.setChecked(True)
            form.addRow("", self.write_to_spreadsheet)
        layout.addLayout(form)
        buttons = QHBoxLayout()
        save = QPushButton("저장")
        cancel = QPushButton("취소")
        save.clicked.connect(self._validate)
        cancel.clicked.connect(self.reject)
        buttons.addStretch(1); buttons.addWidget(cancel); buttons.addWidget(save)
        layout.addLayout(buttons)

    def _validate(self):
        if not self.nickname.text().strip() or "@" not in self.email.text():
            QMessageBox.warning(self, "확인", "별명과 올바른 이메일을 입력해 주세요.")
            return
        if self.account is None and not self.password.text().strip():
            QMessageBox.warning(self, "확인", "비밀번호를 입력해 주세요.")
            self.password.setFocus()
            return
        self.accept()

    def result_account(self):
        account = self.account or Account.create(self.nickname.text().strip(), self.email.text().strip())
        account.nickname = self.nickname.text().strip()
        battletag = self.battletag.text().strip()
        account.battletag = parse_battletag(battletag) or battletag
        account.email = self.email.text().strip()
        account.tags = [tag.strip() for tag in self.tags.text().split(",") if tag.strip()]
        account.memo = self.memo.toPlainText()
        account.favorite = self.favorite.isChecked()
        account.excluded = self.excluded.isChecked()
        return account

    def password_value(self):
        return self.password.text(), self.clear_password.isChecked()


class BattleTagExtractDialog(QDialog):
    CurrentWindow = 2

    def __init__(self, store, *, selected_account=None, parent=None):
        super().__init__(parent)
        self.store = store
        self.setWindowTitle("배틀태그 추출")
        self.resize(620, 440)
        layout = QVBoxLayout(self)
        self.unregistered = QRadioButton("등록되어 있지 않은 계정만 추출")
        self.all_accounts = QRadioButton("모든 계정 추출")
        self.unregistered.setChecked(True)
        layout.addWidget(self.unregistered)
        layout.addWidget(self.all_accounts)

        self.target_count = QLabel()
        layout.addWidget(self.target_count)
        hint = QLabel("체크를 해제한 계정은 배틀태그 추출과 자동 로그인에서 제외됩니다. 변경 사항은 바로 저장됩니다.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.account_list = QListWidget()
        self.account_list.setAccessibleName("배틀태그 추출 및 자동 로그인 대상 계정")
        self._account_items = []
        self._selected_item = None
        for account in self.store.list_accounts():
            if not account.encrypted_password:
                continue
            text = f"{account.nickname} ({account.email})"
            if account.battletag.strip():
                text += f" · {account.battletag}"
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, account.id)
            item.setCheckState(Qt.Unchecked if account.excluded else Qt.Checked)
            self.account_list.addItem(item)
            self._account_items.append((account, item))
            if selected_account and account.id == selected_account.id:
                self._selected_item = item
        layout.addWidget(self.account_list, 1)

        self.save_session = QCheckBox("추출하면서 각 계정 세션도 함께 저장")
        self.save_session.setChecked(True)
        self.fill_empty_nickname = QCheckBox("별명이 기본값(이메일)이면 배틀태그로 자동 채우기")
        self.write_back = QCheckBox("추출된 배틀태그를 연결된 파일(.cell/엑셀)에 자동 반영")
        linked = bool(store.load_settings().spreadsheet_path)
        self.write_back.setEnabled(linked)
        self.write_back.setChecked(linked)
        self.write_back.setToolTip("연결된 .cell, 엑셀 또는 CSV 파일을 백업한 뒤 업데이트합니다.")
        for widget in (self.save_session, self.fill_empty_nickname, self.write_back):
            layout.addWidget(widget)

        buttons = QHBoxLayout()
        self.current_window = QPushButton("현재 열린 배틀넷에서 선택 계정만 추출")
        self._selected_email = selected_account.email if selected_account else ""
        self.current_window.clicked.connect(lambda: self.done(self.CurrentWindow))
        close = QPushButton("닫기")
        close.clicked.connect(self.reject)
        self.extract = QPushButton("추출 시작")
        self.extract.clicked.connect(self.accept)
        buttons.addWidget(self.current_window)
        buttons.addStretch(1)
        buttons.addWidget(close)
        buttons.addWidget(self.extract)
        layout.addLayout(buttons)
        self.account_list.itemChanged.connect(self._save_exclusion)
        self.all_accounts.toggled.connect(self._update_target_count)
        self._update_target_count()

    def _save_exclusion(self, item):
        excluded = item.checkState() == Qt.Unchecked
        try:
            saved = self.store.set_excluded(item.data(Qt.UserRole), excluded)
        except OSError:
            saved = None
        if saved is None:
            with QSignalBlocker(self.account_list):
                item.setCheckState(Qt.Checked if excluded else Qt.Unchecked)
            QMessageBox.warning(self, "배틀태그 추출", "제외 설정을 저장하지 못했습니다.")
        self._update_target_count()

    def _update_target_count(self, *_):
        checklist = [item for account, item in self._account_items
                     if self.mode == "all" or not account.battletag.strip()]
        target_count = sum(item.checkState() == Qt.Checked for item in checklist)
        self.target_count.setText(f"추출 대상: {target_count}개 (제외: {len(checklist) - target_count}개)")
        self.extract.setEnabled(target_count > 0)
        selected = self._selected_item
        can_extract = selected is not None and selected.checkState() == Qt.Checked
        self.current_window.setEnabled(can_extract)
        if selected is None:
            hint = "계정 목록에서 비밀번호가 저장된 계정을 먼저 선택해 주세요."
        elif can_extract:
            hint = f"현재 로그인한 계정이 {self._selected_email}인지 확인해 주세요."
        else:
            hint = EXCLUDED_ACCOUNT_MESSAGE
        self.current_window.setToolTip(hint)

    @property
    def mode(self):
        return "all" if self.all_accounts.isChecked() else "unregistered"


class SettingsDialog(QDialog):
    def __init__(self, settings, restore_callback=None, parent=None):
        super().__init__(parent)
        self.settings = settings
        self.restore_callback = restore_callback
        self.setWindowTitle("설정")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.path = QLineEdit(settings.bnet_install_dir)
        path_row = QHBoxLayout(); path_row.addWidget(self.path)
        detect = QPushButton("자동 탐지"); detect.clicked.connect(self._detect)
        browse = QPushButton("찾아보기"); browse.clicked.connect(self._browse)
        path_row.addWidget(detect); path_row.addWidget(browse)
        form.addRow("Battle.net 설치 경로", path_row)
        self.backup = QCheckBox("전환 전 현재 활성 계정의 세션 자동 백업"); self.backup.setChecked(settings.auto_backup_active_session)
        self.keep = QCheckBox("로그인 상태 유지 체크"); self.keep.setChecked(settings.keep_logged_in)
        self.timeout = QSpinBox(); self.timeout.setRange(5, 120); self.timeout.setValue(settings.login_timeout_sec)
        form.addRow("", self.backup); form.addRow("", self.keep); form.addRow("로그인 창 대기 시간(초)", self.timeout)
        layout.addLayout(form)
        restore = QPushButton("최초 원본 설정 복구")
        restore.clicked.connect(self._restore)
        layout.addWidget(restore)
        buttons=QHBoxLayout(); buttons.addStretch(1)
        cancel=QPushButton("취소"); cancel.clicked.connect(self.reject)
        save=QPushButton("저장"); save.clicked.connect(self.accept)
        buttons.addWidget(cancel); buttons.addWidget(save); layout.addLayout(buttons)

    def _detect(self):
        found = detect_install_dir()
        if found: self.path.setText(str(found))

    def _browse(self):
        selected = QFileDialog.getExistingDirectory(self, "Battle.net 폴더 선택", self.path.text())
        if selected: self.path.setText(selected)

    def _restore(self):
        answer = QMessageBox.question(self, "원본 설정 복구", "최초 백업한 Battle.net 설정과 세션 인증 상태를 복구할까요?")
        if answer == QMessageBox.Yes and self.restore_callback:
            QMessageBox.information(self, "복구", "복구 완료" if self.restore_callback() else "백업을 찾을 수 없습니다.")

    def result_settings(self):
        self.settings.bnet_install_dir = self.path.text().strip()
        self.settings.auto_backup_active_session = self.backup.isChecked()
        self.settings.keep_logged_in = self.keep.isChecked()
        self.settings.login_timeout_sec = self.timeout.value()
        return self.settings


class SpreadsheetPreviewWorker(QThread):
    def __init__(self, path, password, sheet, parent):
        super().__init__(parent)
        self.path = path
        self.password = password
        self.sheet = sheet
        self.data = None
        self.error = ""
        self.needs_password = False

    def run(self):
        try:
            self.data = load_spreadsheet(self.path, self.password, self.sheet)
        except SpreadsheetError as exc:
            self.error = str(exc)
            self.needs_password = isinstance(exc, SpreadsheetOpenError)
        except Exception:
            self.error = "스프레드시트를 읽는 중 문제가 발생했습니다."
        finally:
            self.password = ""


class SpreadsheetDialog(QDialog):
    BATTLETAG_UNSET = "(태그 열에 덮어쓰기 / 지정 안 함)"
    COLUMNS = {
        "email": "이메일/아이디 (필수)",
        "password": "비밀번호 (필수)",
        "nickname": "별명",
        "tags": "태그",
        "memo": "메모",
        "battletag": "배틀태그",
    }

    def __init__(self, store, parent=None):
        super().__init__(parent)
        self.store = store
        self.settings = store.load_settings()
        self.link_settings = None
        self.unlink_requested = False
        self.data = None
        self.detected_mapping = None
        self.preview_worker = None
        self.setWindowTitle("스프레드시트 연결")
        self.resize(800, 670)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.path = QLineEdit(self.settings.spreadsheet_path)
        self.browse = QPushButton("파일 찾기")
        self.browse.clicked.connect(self._browse_file)
        path_row = QHBoxLayout()
        path_row.addWidget(self.path, 1)
        path_row.addWidget(self.browse)
        form.addRow("연결할 파일", path_row)
        formats = QLabel(".xlsx(문서 암호 포함)와 .csv는 한셀이나 엑셀 없이 열 수 있습니다. .cell은 한셀이 필요합니다.")
        formats.setWordWrap(True)
        form.addRow("", formats)

        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.Password)
        self.show_password = QCheckBox("암호 표시")
        self.show_password.toggled.connect(self._show_document_password)
        password_row = QHBoxLayout()
        password_row.addWidget(self.password, 1)
        password_row.addWidget(self.show_password)
        form.addRow("파일 암호", password_row)
        self.remember_password = QCheckBox("파일 암호 안전하게 기억 (DPAPI)")
        self.remember_password.setChecked(bool(self.settings.spreadsheet_encrypted_password))
        form.addRow("", self.remember_password)

        self.load_button = QPushButton("파일 불러오기 / 미리보기")
        self.load_button.clicked.connect(self._load_preview)
        self.sheet = QComboBox()
        self._reset_sheets()
        self.sheet.currentIndexChanged.connect(self._change_sheet)
        form.addRow("시트", self.sheet)
        form.addRow("", self.load_button)
        self.has_header = QCheckBox("첫 행을 열 이름(헤더)으로 사용")
        self.has_header.toggled.connect(self._header_changed)
        form.addRow("", self.has_header)

        self.mappings = {}
        for name, label in self.COLUMNS.items():
            combo = QComboBox()
            combo.addItem(self.BATTLETAG_UNSET if name == "battletag" else "선택 안 함", -1)
            combo.currentIndexChanged.connect(self._render_preview)
            self.mappings[name] = combo
            form.addRow(label, combo)
        layout.addLayout(form)

        password_hint = QLabel(
            "새 계정은 비밀번호가 있는 행만 가져옵니다. 기존 계정 업데이트 시 비밀번호가 비어 있으면 "
            "저장된 비밀번호를 삭제하고 계정을 목록에서 숨깁니다."
        )
        password_hint.setWordWrap(True)
        layout.addWidget(password_hint)
        battletag_hint = QLabel(
            "배틀태그는 선택한 배틀태그 열에 덮어씁니다. 지정하지 않으면 기존 태그 열에 덮어씁니다. "
            "파일 반영은 기존 열에만 저장됩니다."
        )
        battletag_hint.setWordWrap(True)
        layout.addWidget(battletag_hint)
        self.preview_password = QCheckBox("미리보기 비밀번호 표시")
        self.preview_password.toggled.connect(self._render_preview)
        layout.addWidget(self.preview_password)
        self.preview = QTableWidget()
        self.preview.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.preview.setAlternatingRowColors(True)
        self.preview.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        layout.addWidget(self.preview, 1)

        self.auto_sync = QCheckBox("앱 시작 시 자동으로 새로고침")
        self.auto_sync.setChecked(self.settings.spreadsheet_auto_sync_on_start)
        self.update_existing = QCheckBox("기존 계정 정보(비밀번호/별명 등)도 파일 기준으로 업데이트")
        self.update_existing.setChecked(self.settings.spreadsheet_update_existing)
        self.feedback = QLabel("파일을 선택한 뒤 미리보기를 불러오세요.")
        self.feedback.setWordWrap(True)
        layout.addWidget(self.auto_sync)
        layout.addWidget(self.update_existing)
        layout.addWidget(self.feedback)

        buttons = QHBoxLayout()
        self.unlink = QPushButton("연결 해제")
        self.unlink.clicked.connect(self._unlink)
        self.cancel = QPushButton("취소")
        self.cancel.clicked.connect(self.reject)
        self.link = QPushButton("연결 및 동기화")
        self.link.setObjectName("Primary")
        self.link.clicked.connect(self._link)
        buttons.addWidget(self.unlink)
        buttons.addStretch(1)
        buttons.addWidget(self.cancel)
        buttons.addWidget(self.link)
        layout.addLayout(buttons)
        self.path.textChanged.connect(self._path_changed)
        self.password.textChanged.connect(self._invalidate_preview)
        self._set_controls()

    def _normalized_path(self):
        text = self.path.text().strip()
        return os.path.abspath(os.path.expanduser(text)) if text else ""

    def _same_linked_file(self):
        current = os.path.normcase(self._normalized_path())
        linked = os.path.normcase(self.settings.spreadsheet_path)
        return bool(current) and current == linked

    def _reset_sheets(self):
        with QSignalBlocker(self.sheet):
            self.sheet.clear()
            self.sheet.addItem("첫 번째 시트", "")
            if self._same_linked_file() and self.settings.spreadsheet_sheet:
                name = self.settings.spreadsheet_sheet
                self.sheet.addItem(name, name)
                self.sheet.setCurrentIndex(1)

    def _show_document_password(self, show):
        self.password.setEchoMode(QLineEdit.Normal if show else QLineEdit.Password)

    def _path_changed(self, _):
        self._reset_sheets()
        self._invalidate_preview()

    def _invalidate_preview(self, *_):
        if self.data is not None:
            self.data = None
            self.detected_mapping = None
            self.feedback.setText("변경된 설정으로 미리보기를 다시 불러오세요.")
        self._render_preview()

    def _browse_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "연결할 스프레드시트 선택", self.path.text(),
            "스프레드시트 (*.xlsx *.xlsm *.csv *.cell *.xls *.ods);;모든 파일 (*.*)",
        )
        if path:
            self.path.setText(path)
            self._load_preview()

    def _document_password(self):
        if Path(self._normalized_path()).suffix.casefold() == ".csv":
            return ""
        if self.password.text():
            return self.password.text()
        if self._same_linked_file():
            return self.store.get_spreadsheet_password(self.settings) or ""
        return ""

    def _change_sheet(self, _):
        if self.sheet.currentIndex() >= 0:
            self._load_preview()

    def _load_preview(self):
        path = self._normalized_path()
        if not path or self.preview_worker is not None:
            return
        self._invalidate_preview()
        self.preview_password.setChecked(False)
        try:
            password = self._document_password()
        except (RuntimeError, ValueError):
            self.feedback.setText("저장된 암호를 읽을 수 없습니다. 파일 암호를 직접 입력해 주세요.")
            return
        self.preview_worker = SpreadsheetPreviewWorker(path, password, self.sheet.currentData() or "", self)
        self.preview_worker.finished.connect(self._preview_finished)
        self.feedback.setText("스프레드시트를 읽는 중…")
        self._set_controls()
        self.preview_worker.start()

    def _preview_finished(self):
        worker, self.preview_worker = self.preview_worker, None
        self.data = worker.data
        error, needs_password = worker.error, worker.needs_password
        worker.deleteLater()
        if self.data is None:
            self.feedback.setText(error)
            self._render_preview()
            if needs_password:
                self.password.setFocus()
                self.password.selectAll()
            return

        with QSignalBlocker(self.sheet):
            self.sheet.clear()
            for name in self.data.sheet_names:
                self.sheet.addItem(name, name)
            self.sheet.setCurrentText(self.data.selected_sheet)
        self.detected_mapping = detect_columns(self.data.rows)
        mapping = self.detected_mapping
        if self._same_linked_file() and self.data.selected_sheet == self.settings.spreadsheet_sheet:
            if self.settings.spreadsheet_col_email >= 0:
                mapping = ColumnMapping.from_settings(self.settings)
        with QSignalBlocker(self.has_header):
            self.has_header.setChecked(mapping.has_header)
        self._populate_mappings(mapping)
        self.feedback.setText("첫 15개 행을 표시합니다." if self.data.rows else "선택한 시트에 데이터가 없습니다.")
        self._render_preview()

    def _current_mapping(self):
        return ColumnMapping(
            self.has_header.isChecked(),
            **{f"{name}_col": combo.currentData() for name, combo in self.mappings.items()},
        )

    def _column_names(self):
        if self.data is None:
            return []
        rows = self.data.rows
        width = max(map(len, rows), default=0)
        has_named_headers = self.has_header.isChecked() and self.detected_mapping.has_header
        header = rows[0] if has_named_headers and rows else []
        names = []
        for index in range(width):
            column = f"{index + 1}열"
            name = cell_text(header, index).strip()
            names.append(f"{column} · {name}" if name else column)
        return names

    def _populate_mappings(self, mapping):
        names = self._column_names()
        for name, combo in self.mappings.items():
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItem(self.BATTLETAG_UNSET if name == "battletag" else "선택 안 함", -1)
                for index, label in enumerate(names):
                    combo.addItem(label, index)
                combo.setCurrentIndex(max(0, combo.findData(getattr(mapping, f"{name}_col"))))

    def _header_changed(self, _):
        self._populate_mappings(self._current_mapping())
        self._render_preview()

    def _render_preview(self, *_):
        names = self._column_names()
        rows = self.data.rows if self.data else []
        rows = (rows[1:] if self.has_header.isChecked() else rows)[:15]
        password_col = self.mappings["password"].currentData()
        self.preview.setRowCount(len(rows))
        self.preview.setColumnCount(len(names))
        self.preview.setHorizontalHeaderLabels(names)
        for row_index, row in enumerate(rows):
            for column in range(len(names)):
                value = cell_text(row, column)
                if value and column == password_col and not self.preview_password.isChecked():
                    value = "••••••"
                self.preview.setItem(row_index, column, QTableWidgetItem(value))
        self._set_controls()

    def _set_controls(self):
        busy = self.preview_worker is not None
        path = self._normalized_path()
        is_csv = Path(path).suffix.casefold() == ".csv"
        self.password.setPlaceholderText("저장된 암호 사용" if self._same_linked_file()
                                         and self.settings.spreadsheet_encrypted_password else "")
        for widget in (self.path, self.browse, self.cancel):
            widget.setEnabled(not busy)
        for widget in (self.password, self.show_password, self.remember_password):
            widget.setEnabled(not busy and not is_csv)
        self.sheet.setEnabled(not busy and not is_csv and self.sheet.count() > 1)
        self.load_button.setEnabled(not busy and bool(path))
        self.unlink.setEnabled(not busy and bool(self.settings.spreadsheet_path))
        for widget in (self.has_header, self.preview_password, *self.mappings.values()):
            widget.setEnabled(not busy and self.data is not None)
        required_selected = all(self.mappings[name].currentIndex() > 0 for name in ("email", "password"))
        self.link.setEnabled(not busy and self.data is not None and required_selected)

    def _link(self):
        if self.data is None:
            return
        mapping = self._current_mapping()
        try:
            mapping.validate()
        except SpreadsheetError as exc:
            self.feedback.setText(str(exc))
            return
        settings = replace(
            self.settings,
            spreadsheet_path=self._normalized_path(),
            spreadsheet_sheet=self.data.selected_sheet,
            spreadsheet_has_header=mapping.has_header,
            spreadsheet_auto_sync_on_start=self.auto_sync.isChecked(),
            spreadsheet_update_existing=self.update_existing.isChecked(),
            **{f"spreadsheet_col_{name}": getattr(mapping, f"{name}_col") for name in self.COLUMNS},
        )
        try:
            password = self._document_password() if self.remember_password.isChecked() else None
            self.store.set_spreadsheet_password(settings, password)
        except (RuntimeError, ValueError):
            self.feedback.setText("파일 암호를 저장할 수 없습니다. 암호를 다시 입력해 주세요.")
            return
        self.link_settings = settings
        self.accept()

    def _unlink(self):
        defaults = AppSettings()
        self.link_settings = replace(self.settings, **{
            field.name: getattr(defaults, field.name)
            for field in fields(defaults) if field.name.startswith("spreadsheet_")
        })
        self.unlink_requested = True
        self.accept()

    def reject(self):
        if self.preview_worker is None:
            super().reject()

    def closeEvent(self, event):
        if self.preview_worker is not None:
            event.ignore()
        else:
            super().closeEvent(event)
