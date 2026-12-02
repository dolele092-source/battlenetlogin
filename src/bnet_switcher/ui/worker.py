import os
from contextlib import ExitStack

from PySide6.QtCore import QThread, Signal


class ActionWorker(QThread):
    status_changed = Signal(str)
    item_completed = Signal(object)
    completed = Signal(bool, str)

    def __init__(self, action, service=None, parent=None, *, reports_items=False):
        super().__init__(parent)
        self.action = action
        self.service = service
        self.result = None
        self.details = None
        self.reports_items = reports_items

    def run(self):
        emit = self.status_changed.emit
        previous_status = self.service.status if self.service is not None else None
        if self.service is not None:
            self.service.status = emit
        try:
            with ExitStack() as stack:
                if self.service is not None and os.name == "nt":
                    import pythoncom

                    # Each worker thread needs its own COM initialization for UI Automation.
                    pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
                    stack.callback(pythoncom.CoUninitialize)
                if self.reports_items:
                    success, message, self.details = self.action(emit, self.item_completed.emit)
                else:
                    success, message = self.action(emit)
        except Exception as exc:
            success, message = False, str(exc)
        finally:
            if self.service is not None:
                self.service.status = previous_status
        self.result = bool(success), str(message)
        self.completed.emit(*self.result)

    def cancel(self):
        if self.service is not None and hasattr(self.service, "cancel"):
            self.service.cancel()
