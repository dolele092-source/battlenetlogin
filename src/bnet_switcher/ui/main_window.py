from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import (QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QTableWidget, QTableWidgetItem, QAbstractItemView, QProgressBar, QMessageBox,
    QApplication, QInputDialog, QToolTip)
from bnet_switcher.core.auto_login import AutoLoginService, EXCLUDED_ACCOUNT_MESSAGE
from bnet_switcher.core.crypto import CryptoError
from bnet_switcher.core.process_manager import close_battlenet
from bnet_switcher.core.spreadsheet_sync import (
    OOXML_EXTENSIONS, WORKBOOK_EXTENSIONS, ColumnMapping, SpreadsheetError, SpreadsheetOpenError,
    load_spreadsheet, sync_accounts_from_rows, upsert_account_to_spreadsheet, write_battletags_to_spreadsheet,
)
from bnet_switcher.ui.theme import STYLE
from bnet_switcher.ui.dialogs import AccountDialog, BattleTagExtractDialog, SettingsDialog, SpreadsheetDialog
from bnet_switcher.ui.resources import load_app_icon
from bnet_switcher.ui.worker import ActionWorker


def format_last_login(timestamp):
    if not timestamp:
        return "-"
    try:
        return datetime.fromisoformat(timestamp).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return "-"


def mask_email(email: str) -> str:
    local, separator, domain = email.partition("@")
    if (not separator or not local or any(char.isspace() for char in local)
            or not all(label.replace("-", "").isalnum() for label in domain.split("."))):
        return "*" * len(email)

    local_prefix = min(2, len(local) - 1)
    masked_local = local[:local_prefix] + "*" * (len(local) - local_prefix)
    domain_name, dot, tld = domain.rpartition(".")
    if not dot:
        domain_name, tld = domain, ""
    domain_prefix = min(1, len(domain_name) - 1)
    masked_domain = domain_name[:domain_prefix] + "*" * (len(domain_name) - domain_prefix)
    return f"{masked_local}@{masked_domain}{dot}{tld}"


class MainWindow(QMainWindow):
    def __init__(self, store=None, sessions=None, parent=None):
        super().__init__(parent)
        self.setWindowIcon(load_app_icon())
        self.store, self.sessions = store, sessions
        self.service = AutoLoginService(store, sessions) if store and sessions else None
        self.accounts = store.list_accounts() if store else []
        self.favorite_only = False
        self.mask_emails = True
        self._revealed_email_ids: set[str] = set()
        self.worker = None
        self.work_completion = None
        self.setWindowTitle("Battle.net 계정 전환기")
        self.setMinimumSize(920, 620)
        self.resize(1100, 720)
        self.setStyleSheet(STYLE)
        root = QWidget(); layout = QVBoxLayout(root); layout.setContentsMargins(22,18,22,18); layout.setSpacing(14)
        header = QHBoxLayout()
        title = QLabel("Battle.net 계정 전환기"); title.setStyleSheet("font-size:20pt;font-weight:700;color:#f8fafc")
        self.search = QLineEdit(); self.search.setPlaceholderText("별명, 배틀태그, 이메일, 태그 검색..."); self.search.textChanged.connect(self.refresh)
        self.fav_button = QPushButton("★ 즐겨찾기만"); self.fav_button.setCheckable(True); self.fav_button.clicked.connect(self.toggle_favorites)
        self.mask_email_button = QPushButton("이메일 가리기")
        self.mask_email_button.setObjectName("MaskEmails")
        self.mask_email_button.setCheckable(True)
        self.mask_email_button.setToolTip("이메일 모자이크 켜기/끄기")
        self.mask_email_button.clicked.connect(self.toggle_email_mask)
        add = QPushButton("+ 계정 추가"); add.clicked.connect(self.add_account)
        imp = QPushButton("기존 계정 가져오기"); imp.clicked.connect(self.import_accounts)
        settings = QPushButton("설정"); settings.clicked.connect(self.edit_settings)
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(self.search, 2)
        for widget in (self.fav_button, self.mask_email_button, add, imp, settings):
            header.addWidget(widget)
        layout.addLayout(header)

        spreadsheet_actions = QHBoxLayout()
        self.link_spreadsheet_button = QPushButton("스프레드시트 연결")
        self.link_spreadsheet_button.clicked.connect(self.link_spreadsheet)
        self.refresh_spreadsheet_button = QPushButton("파일 새로고침")
        self.refresh_spreadsheet_button.clicked.connect(self.refresh_linked_spreadsheet)
        self.write_battletags_button = QPushButton("배틀태그 파일에 저장")
        self.write_battletags_button.clicked.connect(self.write_linked_battletags)
        self.extract_battletag_button = QPushButton("배틀태그 추출")
        self.extract_battletag_button.clicked.connect(self.extract_battletags)
        spreadsheet_actions.addWidget(self.link_spreadsheet_button)
        spreadsheet_actions.addWidget(self.refresh_spreadsheet_button)
        spreadsheet_actions.addWidget(self.write_battletags_button)
        spreadsheet_actions.addWidget(self.extract_battletag_button)
        spreadsheet_actions.addStretch(1)
        layout.addLayout(spreadsheet_actions)
        self.work_sensitive_widgets = [
            self.mask_email_button, add, imp, settings, self.link_spreadsheet_button, self.extract_battletag_button,
        ]
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(["★", "제외", "별명", "배틀태그", "이메일", "태그", "상태", "마지막 로그인"])
        self.table.setColumnWidth(0, 42)
        self.table.setColumnWidth(1, 58)
        self.table.setColumnWidth(3, 135)
        self.table.setColumnWidth(4, 195)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows); self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers); self.table.setAlternatingRowColors(True); self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemDoubleClicked.connect(self._account_cell_double_clicked)
        self.table.itemClicked.connect(self._account_cell_clicked)
        layout.addWidget(self.table,1)
        actions=QHBoxLayout()
        for label, slot, primary in [("로그인 / 전환 (하이브리드)",self.switch,True),("강제 재로그인",self.force_switch,False),("로그인 창에 지금 입력",self.fill_open,False),("현재 세션 저장",self.save_session,False),("수정",self.edit_account,False),("삭제",self.delete_account,False),("배틀넷 종료",self.close_bnet,False)]:
            button=QPushButton(label); button.clicked.connect(slot)
            if primary: button.setObjectName("Primary")
            actions.addWidget(button)
            self.work_sensitive_widgets.append(button)
        layout.addLayout(actions)
        status=QHBoxLayout(); self.active=QLabel("활성 계정: 없음"); self.message=QLabel("계정을 선택해 주세요.")
        self.active.setTextFormat(Qt.PlainText)
        self.progress=QProgressBar(); self.progress.setRange(0,0); self.progress.hide()
        self.cancel=QPushButton("작업 취소"); self.cancel.setEnabled(False); self.cancel.clicked.connect(self.cancel_work)
        status.addWidget(self.active); status.addWidget(self.message,1); status.addWidget(self.progress); status.addWidget(self.cancel)
        layout.addLayout(status)
        self.setCentralWidget(root); self.refresh()

    @staticmethod
    def _matches_search(account, query):
        return query in " ".join([account.nickname, account.battletag, account.email, *account.tags]).casefold()

    def filter_accounts(self, query="", favorites=False):
        query = query.casefold()
        return [a for a in self.accounts if a.encrypted_password and (not favorites or a.favorite)
                and self._matches_search(a, query)]

    def _display_identity(self, account):
        if not self.mask_emails or account.id in self._revealed_email_ids:
            return account.nickname, account.email
        email = mask_email(account.email)
        # Battle.net's imported records can use the email itself as their nickname.
        nickname = email if account.nickname.casefold() == account.email.casefold() else account.nickname
        return nickname, email

    def refresh(self, *_):
        current = self.table.currentItem()
        selected = (current.data(Qt.UserRole), current.column()) if current and current.isSelected() else None
        active_account = None
        if self.store:
            self.accounts = self.store.list_accounts()
            settings = self.store.load_settings()
            mask_emails = settings.mask_emails is not False
            if self.mask_emails != mask_emails:
                self._revealed_email_ids.clear()
                self.mask_emails = mask_emails
            active_account = next((a for a in self.accounts if a.id == settings.last_active_account_id), None)
        self.mask_email_button.setChecked(self.mask_emails)
        self.mask_email_button.setEnabled(self.store is not None and self.worker is None)
        active_name = "없음"
        if active_account:
            nickname, email = self._display_identity(active_account)
            active_name = f"{nickname} ({email})"
        self.active.setText(f"활성 계정: {active_name}")
        self._refresh_spreadsheet_button()
        self.extract_battletag_button.setEnabled(self.service is not None and self.worker is None)
        rows=self.filter_accounts(self.search.text(),self.favorite_only)
        self.table.setSortingEnabled(False); self.table.setRowCount(len(rows))
        for row,a in enumerate(rows):
            status = "세션 저장됨" if a.has_session else ("비밀번호 저장됨" if a.excluded else "자동입력 준비")
            nickname, email = self._display_identity(a)
            values = ["★" if a.favorite else "☆", "☑" if a.excluded else "☐",
                      nickname, a.battletag, email, ", ".join(a.tags),
                      status, format_last_login(a.last_login_at)]
            for col,value in enumerate(values):
                item=QTableWidgetItem(value); item.setData(Qt.UserRole,a.id); self.table.setItem(row,col,item)
            self.table.item(row,0).setTextAlignment(Qt.AlignCenter)
            exclusion = self.table.item(row, 1)
            exclusion.setTextAlignment(Qt.AlignCenter)
            exclusion.setToolTip("클릭하여 제외 해제" if a.excluded
                                 else "클릭하여 배틀태그 추출 및 자동 로그인에서 제외")
            if a.battletag:
                self.table.item(row, 3).setToolTip("클릭하여 배틀태그 복사")
            if self.mask_emails:
                self.table.item(row, 4).setToolTip(
                    "클릭하여 이메일 가리기" if a.id in self._revealed_email_ids else "클릭하여 이메일 보기",
                )
        self.table.setSortingEnabled(True)
        if selected and not self._select_account_row(*selected):
            self.table.clearSelection()

    def _select_account_row(self, account_id, column=2, *, scroll=False):
        for row in range(self.table.rowCount()):
            item = self.table.item(row, column)
            if item.data(Qt.UserRole) == account_id:
                self.table.setCurrentItem(item)
                if scroll:
                    self.table.scrollToItem(item)
                return True
        return False

    def selected_account(self):
        item = self.table.currentItem()
        if self.store is not None and item is not None and item.isSelected():
            return self.store.get_account(item.data(Qt.UserRole))
        return None

    def toggle_favorites(self, checked): self.favorite_only=checked; self.refresh()

    def toggle_email_mask(self, checked):
        if self.store is None or self.worker is not None:
            self.mask_email_button.setChecked(self.mask_emails)
            return
        try:
            settings = self.store.load_settings()
            settings.mask_emails = checked
            self.store.save_settings(settings)
        except (OSError, ValueError):
            self.mask_email_button.setChecked(self.mask_emails)
            self.message.setText("이메일 가리기 설정을 저장하지 못했습니다.")
            return
        self._revealed_email_ids.clear()
        self.refresh()

    def _account_cell_clicked(self, item):
        column = item.column()
        if self.store is None or self.worker is not None or column not in (0, 1, 3, 4):
            return
        if column == 4 and not self.mask_emails:
            return
        account = self.store.get_account(item.data(Qt.UserRole))
        if account is None:
            return
        if column == 3:
            if account.battletag:
                QApplication.clipboard().setText(account.battletag)
                self.message.setText(f"배틀태그 복사됨: {account.battletag}")
            return
        if column == 4:
            if account.id in self._revealed_email_ids:
                self._revealed_email_ids.remove(account.id)
            else:
                self._revealed_email_ids.add(account.id)
            self.refresh()
            return
        if column == 0:
            account.favorite = not account.favorite
            self.store.update_account(account)
        else:
            try:
                saved = self.store.set_excluded(account.id, not account.excluded)
            except OSError:
                saved = None
            if saved is None:
                self.message.setText("제외 설정을 저장하지 못했습니다.")
                return
        self.refresh()
        self._select_account_row(account.id, column)

    def _account_cell_double_clicked(self, item):
        column = item.column()
        if column in (2, 5, 6, 7) or (column == 4 and not self.mask_emails):
            self.switch()

    def add_account(self):
        if self.store is None or self.worker is not None:
            return
        try:
            settings = self.store.load_settings()
            dialog = AccountDialog(parent=self, has_linked_spreadsheet=bool(settings.spreadsheet_path))
            try:
                if not dialog.exec():
                    return
                account = dialog.result_account()
                password, _ = dialog.password_value()
                checkbox = dialog.write_to_spreadsheet
                write_to_file = checkbox is not None and checkbox.isChecked()
            finally:
                dialog.deleteLater()
            account.encrypted_password = self.store.encrypt_password(password)
            account = self.store.add_account(account)
        except ValueError as exc:
            QMessageBox.warning(self, "계정 추가", str(exc))
            return
        except OSError:
            QMessageBox.warning(self, "계정 추가", "계정 데이터를 읽거나 저장할 수 없습니다.")
            return
        except CryptoError:
            QMessageBox.warning(self, "계정 추가", "비밀번호를 암호화할 수 없습니다.")
            return

        if self.favorite_only and not account.favorite:
            self.favorite_only = False
            self.fav_button.setChecked(False)
        if not self._matches_search(account, self.search.text().casefold()):
            with QSignalBlocker(self.search):
                self.search.clear()
        self.refresh()
        self._select_account_row(account.id, scroll=True)
        self.message.setText(f"'{account.nickname}' 계정을 추가했습니다.")

        if write_to_file:
            mapping = ColumnMapping.from_settings(settings)
            if mapping.email_col < 0 or mapping.password_col < 0:
                QMessageBox.warning(
                    self, "연결된 파일", "계정은 앱에 저장되었습니다. 연결 설정에서 이메일과 비밀번호 열을 지정해 주세요.",
                )
            else:
                self._write_linked_account(settings, mapping, account, password)

    def edit_account(self):
        account = self.selected_account()
        if not account:
            return
        dialog = AccountDialog(account, self)
        if not dialog.exec():
            return
        updated = dialog.result_account()
        password, clear = dialog.password_value()
        try:
            if clear:
                updated.encrypted_password = None
            elif password:
                updated.encrypted_password = self.store.encrypt_password(password)
            self.store.update_account(updated)
        except ValueError as exc:
            QMessageBox.warning(self, "계정 수정", str(exc))
            return
        self.refresh()

    def delete_account(self):
        account=self.selected_account()
        if account and QMessageBox.question(self,"계정 삭제",f"{account.nickname} 계정을 삭제할까요?")==QMessageBox.Yes:
            self.store.delete_account(account.id); self.sessions.delete_session_snapshot(account.id); self.refresh()

    def import_accounts(self):
        added=self.store.import_saved_emails()
        QMessageBox.information(
            self, "가져오기",
            f"기존 이메일 {len(added)}개를 가져왔습니다. 스프레드시트 동기화로 비밀번호가 저장되면 목록에 표시됩니다.",
        )
        self.refresh()

    def edit_settings(self):
        settings=self.store.load_settings()
        dialog=SettingsDialog(settings,self.sessions.restore_initial_backup,self)
        if dialog.exec(): self.store.save_settings(dialog.result_settings())

    def _refresh_spreadsheet_button(self):
        path = self.store.load_settings().spreadsheet_path if self.store else ""
        self.link_spreadsheet_button.setEnabled(bool(self.store) and self.worker is None)
        self.refresh_spreadsheet_button.setEnabled(bool(path) and self.worker is None)
        self.refresh_spreadsheet_button.setToolTip(Path(path).name if path else "연결된 파일 없음")
        self.write_battletags_button.setEnabled(bool(path) and self.worker is None)

    def _run(self, callback, *, completion=None, spreadsheet=False, reports_items=False):
        if self.worker is not None:
            return
        service = None if spreadsheet else self.service
        if service is not None:
            service.cancel_event.clear()
        worker = ActionWorker(lambda _emit, *args: callback(*args), service, self, reports_items=reports_items)
        self.worker = worker
        self.work_completion = completion
        worker.status_changed.connect(self.message.setText)
        worker.item_completed.connect(self.refresh)
        worker.finished.connect(self._finished)
        for widget in self.work_sensitive_widgets:
            widget.setEnabled(False)
        self.table.setEnabled(False)
        self._refresh_spreadsheet_button()
        self.progress.show()
        self.cancel.setEnabled(not spreadsheet)
        worker.start()

    def _finished(self):
        worker, self.worker = self.worker, None
        completion, self.work_completion = self.work_completion, None
        ok, message = worker.result
        worker.deleteLater()
        for widget in self.work_sensitive_widgets:
            widget.setEnabled(True)
        self.table.setEnabled(True)
        self.progress.hide()
        self.cancel.setEnabled(False)
        self.message.setText(message)
        self.refresh()
        if completion is not None:
            if worker.reports_items:
                completion(ok, message, worker.details)
            else:
                completion(ok, message)

    @staticmethod
    def _sync_message(result):
        return (f"동기화 완료: 신규 {result.added}개 추가, 기존 {result.updated}개 업데이트"
                f", {result.skipped}개 건너뜀")

    def _sync_toast(self, ok, message):
        if ok:
            button = self.refresh_spreadsheet_button
            QToolTip.showText(button.mapToGlobal(button.rect().bottomLeft()), message, button, button.rect(), 4500)

    def link_spreadsheet(self):
        if self.worker is not None or not self.store:
            return
        dialog = SpreadsheetDialog(self.store, self)
        accepted = dialog.exec()
        settings, data, unlink = dialog.link_settings, dialog.data, dialog.unlink_requested
        dialog.deleteLater()
        if not accepted:
            return
        if unlink:
            self.store.save_settings(settings)
            self.message.setText("스프레드시트 연결을 해제했습니다.")
            self.refresh()
            return

        def apply_link():
            result = sync_accounts_from_rows(
                self.store, data.rows, ColumnMapping.from_settings(settings),
                settings.spreadsheet_update_existing,
            )
            self.store.save_settings(settings)
            return True, self._sync_message(result)

        self.message.setText("스프레드시트 계정을 동기화하는 중…")
        self._run(apply_link, completion=self._sync_toast, spreadsheet=True)

    def schedule_spreadsheet_sync(self):
        settings = self.store.load_settings()
        path = settings.spreadsheet_path
        extension = Path(path).suffix.casefold()
        if (path and settings.spreadsheet_auto_sync_on_start
                and (settings.spreadsheet_encrypted_password or extension in OOXML_EXTENSIONS or extension == ".csv")):
            QTimer.singleShot(300, self, lambda: self.refresh_linked_spreadsheet(startup=True))

    def refresh_linked_spreadsheet(self, *, startup=False, password=None):
        if self.worker is not None or not self.store:
            return
        if startup and QApplication.activeModalWidget() is not None:
            return
        settings = self.store.load_settings()
        if not settings.spreadsheet_path:
            return
        retry_password = False

        def refresh_from_file():
            nonlocal retry_password
            try:
                file_password = self._linked_file_password(settings, password)
                data = load_spreadsheet(settings.spreadsheet_path, file_password, settings.spreadsheet_sheet)
            except SpreadsheetOpenError as exc:
                retry_password = True
                return False, str(exc)
            result = sync_accounts_from_rows(
                self.store, data.rows, ColumnMapping.from_settings(settings),
                settings.spreadsheet_update_existing,
            )
            return True, self._sync_message(result)

        def after_refresh(ok, message):
            if startup:
                return
            self._sync_toast(ok, message)
            if not ok and retry_password:
                supplied, accepted = QInputDialog.getText(
                    self, "파일 암호", f"{message}\n파일 암호를 입력해 다시 시도하세요.",
                    QLineEdit.Password,
                )
                if accepted:
                    self.refresh_linked_spreadsheet(password=supplied)

        self.message.setText("연결된 파일을 새로고침하는 중…")
        self._run(refresh_from_file, completion=after_refresh, spreadsheet=True)

    def closeEvent(self, event):
        if self.worker is not None:
            self.message.setText("현재 작업이 끝난 뒤 창을 닫아 주세요.")
            event.ignore()
        else:
            super().closeEvent(event)

    def _write_linked_account(self, settings, mapping, account, password, doc_password=None):
        retry_password = False

        def write():
            nonlocal retry_password
            try:
                file_password = self._linked_file_password(settings, doc_password)
                upsert_account_to_spreadsheet(
                    settings.spreadsheet_path, account, password, mapping, settings.spreadsheet_sheet, file_password,
                )
            except SpreadsheetOpenError as exc:
                retry_password = True
                return False, str(exc)
            except SpreadsheetError as exc:
                return False, str(exc)
            return True, "계정 추가 및 파일 반영 완료"

        def finish(ok, message):
            if ok:
                return
            if retry_password:
                supplied, accepted = QInputDialog.getText(
                    self, "파일 암호", f"{message}\n파일 암호를 입력해 다시 시도하세요.",
                    QLineEdit.Password,
                )
                if accepted:
                    self._write_linked_account(settings, mapping, account, password, supplied)
                    return
                self.message.setText("계정은 앱에 저장되었습니다. 파일 반영이 취소되었습니다.")
                return
            QMessageBox.warning(self, "연결된 파일", f"계정은 앱에 저장되었습니다.\n{message}")

        self._run(write, completion=finish, spreadsheet=True)

    def _linked_file_password(self, settings, supplied_password):
        if supplied_password is not None:
            return supplied_password
        if Path(settings.spreadsheet_path).suffix.casefold() in WORKBOOK_EXTENSIONS:
            try:
                return self.store.get_spreadsheet_password(settings) or ""
            except (RuntimeError, ValueError):
                raise SpreadsheetOpenError("저장된 파일 암호를 읽을 수 없습니다.") from None
        return ""

    def write_linked_battletags(self, *, account_ids=None, password=None, completion=None):
        if self.worker is not None or not self.store:
            return
        settings = self.store.load_settings()
        if not settings.spreadsheet_path:
            return
        retry_password = False

        def write():
            nonlocal retry_password
            try:
                file_password = self._linked_file_password(settings, password)
                mapping = ColumnMapping.from_settings(settings)
                result = write_battletags_to_spreadsheet(
                    settings.spreadsheet_path, self.store, mapping, settings.spreadsheet_sheet,
                    file_password, account_ids=account_ids,
                )
            except SpreadsheetOpenError as exc:
                retry_password = True
                return False, str(exc)
            return True, f"파일 반영 완료 ({result.updated_rows}개 행 업데이트)"

        def finish(ok, message):
            if not ok and retry_password:
                supplied, accepted = QInputDialog.getText(
                    self, "파일 암호", f"{message}\n파일 암호를 입력해 다시 시도하세요.", QLineEdit.Password,
                )
                if accepted:
                    self.write_linked_battletags(account_ids=account_ids, password=supplied, completion=completion)
                    return
                message = "파일 반영이 취소되었습니다."
                self.message.setText(message)
            if completion is not None:
                completion(ok, message)

        self.message.setText("연결된 파일에 배틀태그를 저장하는 중…")
        self._run(write, completion=finish, spreadsheet=True)

    def extract_battletags(self):
        if self.worker is not None or self.service is None:
            return
        selected = self.selected_account()
        dialog = BattleTagExtractDialog(self.store, selected_account=selected, parent=self)
        choice = dialog.exec()
        mode = dialog.mode
        save_session = dialog.save_session.isChecked()
        fill_empty_nickname = dialog.fill_empty_nickname.isChecked()
        write_back = dialog.write_back.isChecked()
        dialog.deleteLater()
        self.refresh()
        if choice == BattleTagExtractDialog.CurrentWindow and selected is not None:
            account = self.store.get_account(selected.id)
            if account is not None:
                self._run(lambda: self.service.extract_battletag_from_open_window(account, _preserve_cancel=True))
        elif choice == BattleTagExtractDialog.DialogCode.Accepted:
            def complete(ok, message, result):
                if write_back and result is not None and result.extracted_count:
                    account_ids = {item.account_id for item in result.items if item.status == "extracted"}
                    self.write_linked_battletags(
                        account_ids=account_ids,
                        completion=lambda _ok, write_message: self._show_battletag_summary(
                            ok, f"{message}\n{write_message}", result,
                        ),
                    )
                else:
                    self._show_battletag_summary(ok, message, result)

            self._run(
                lambda progress: self.service.extract_battletags_batch(
                    mode, save_session, fill_empty_nickname, progress_callback=progress, _preserve_cancel=True,
                ),
                completion=complete, reports_items=True,
            )

    def _show_battletag_summary(self, ok, message, result):
        if result is None:
            QMessageBox.warning(self, "배틀태그 추출", message)
            return
        status_labels = {"extracted": "성공", "verification_required": "인증 필요", "failed": "실패", "skipped": "건너뜀"}
        details = []
        for item in result.items:
            tag = f" · {item.battletag}" if item.battletag else ""
            details.append(f"{item.email} · {status_labels[item.status]}{tag} · {item.message}")
        box = QMessageBox(QMessageBox.Information, "배틀태그 추출", message, QMessageBox.Ok, self)
        box.setTextFormat(Qt.PlainText)
        if details:
            box.setDetailedText("\n".join(details))
        box.exec()

    def _selected_login_account(self):
        account = self.selected_account()
        if account and account.excluded:
            self.message.setText(EXCLUDED_ACCOUNT_MESSAGE)
            return None
        return account

    def switch(self):
        account = self._selected_login_account()
        if account and self.service:
            self._run(lambda: self.service.switch_account(account, _preserve_cancel=True))

    def force_switch(self):
        account = self._selected_login_account()
        if account and self.service:
            self._run(lambda: self.service.switch_account(account, force_relogin=True, _preserve_cancel=True))

    def fill_open(self):
        account = self._selected_login_account()
        if account and self.service:
            self._run(lambda: self.service.fill_open_login_window(account, _preserve_cancel=True))

    def save_session(self):
        account = self.selected_account()
        if account and self.service:
            self._run(lambda: self.service.save_current_session(account))

    def close_bnet(self):
        def close():
            if close_battlenet():
                return True, "Battle.net을 종료했습니다."
            return False, "Battle.net 프로세스가 종료되지 않았습니다."

        self._run(close)
    def cancel_work(self):
        if self.worker:self.worker.cancel()
