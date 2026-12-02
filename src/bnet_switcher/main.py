import ctypes
import logging
import os
import sys
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtWidgets import QApplication

from bnet_switcher.core.session_manager import SessionManager
from bnet_switcher.core.store import AccountStore
from bnet_switcher.ui.main_window import MainWindow
from bnet_switcher.ui.resources import load_app_icon
from bnet_switcher.ui.worker import ActionWorker


def configure_battletag_logging(data_dir):
    logger = logging.getLogger("bnet_switcher.battletag")
    if logger.handlers:
        return
    try:
        handler = RotatingFileHandler(data_dir / "app.log", maxBytes=512 * 1024, backupCount=1, encoding="utf-8")
    except OSError:
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)


def main():
    smoke = "--smoke-test" in sys.argv
    if smoke:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("BattleNetLoginSwitcher.App")
        except (AttributeError, OSError):
            pass
    app = QApplication(sys.argv)
    app.setWindowIcon(load_app_icon())
    if smoke:
        return smoke_test()
    store = AccountStore()
    configure_battletag_logging(store.root)
    sessions = SessionManager(data_dir=store.root)
    window = MainWindow(store, sessions)
    window.show()
    window.schedule_spreadsheet_sync()
    return app.exec()


def smoke_test():
    from openpyxl import Workbook
    from bnet_switcher.core.spreadsheet_sync import load_spreadsheet

    def check_worker_imports(_emit):
        # Exercise the packaged login backend on its worker thread without enumerating windows.
        from pywinauto import Desktop
        import pywintypes
        from win32com.client import DispatchEx

        Desktop(backend="uia")
        assert callable(pywintypes.Time) and callable(DispatchEx)
        return True, ""

    with tempfile.TemporaryDirectory(prefix="bnet-switcher-smoke-") as directory:
        root = Path(directory)
        store = AccountStore(root / "store")
        sessions = SessionManager(root / "roaming", root / "local", store.root)
        sheet = root / "sample.xlsx"
        workbook = Workbook()
        workbook.active.append(["email", "password"])
        workbook.save(sheet)
        workbook.close()
        assert load_spreadsheet(sheet).rows == [["email", "password"]]
        window = MainWindow(store, sessions)
        assert not QApplication.windowIcon().pixmap(16, 16).isNull()
        assert not window.windowIcon().pixmap(16, 16).isNull()
        ready = window.table.columnCount() == 8 and window.table.rowCount() == 0
        worker = ActionWorker(check_worker_imports, window.service)
        worker.start()
        worker.wait()
        ready = ready and worker.result[0]
        window.close()
        return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
