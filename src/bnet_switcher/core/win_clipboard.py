"""Temporary Win32 clipboard text for the login worker."""

import ctypes
import logging
import time
from contextlib import contextmanager, suppress
from ctypes import wintypes


CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
_battletag_log = logging.getLogger("bnet_switcher.battletag")


def _function(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


class WinClipboard:
    def __init__(self):
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        hwnd, handle = wintypes.HWND, wintypes.HANDLE
        uint, boolean = wintypes.UINT, wintypes.BOOL
        self.create_window = _function(
            user32, "CreateWindowExW", hwnd, wintypes.DWORD,
            wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            hwnd, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        )
        self.destroy_window = _function(user32, "DestroyWindow", boolean, hwnd)
        self.open = _function(user32, "OpenClipboard", boolean, hwnd)
        self.close = _function(user32, "CloseClipboard", boolean)
        self.empty = _function(user32, "EmptyClipboard", boolean)
        self.count_formats = _function(user32, "CountClipboardFormats", ctypes.c_int)
        self.available = _function(user32, "IsClipboardFormatAvailable", boolean, uint)
        self.get_data = _function(user32, "GetClipboardData", handle, uint)
        self.set_data = _function(user32, "SetClipboardData", handle, uint, handle)
        self.sequence = _function(user32, "GetClipboardSequenceNumber", wintypes.DWORD)
        self.register_format = _function(
            user32, "RegisterClipboardFormatW", uint, wintypes.LPCWSTR,
        )
        self.alloc = _function(kernel32, "GlobalAlloc", handle, uint, ctypes.c_size_t)
        self.lock = _function(kernel32, "GlobalLock", wintypes.LPVOID, handle)
        self.unlock = _function(kernel32, "GlobalUnlock", boolean, handle)
        self.free = _function(kernel32, "GlobalFree", handle, handle)

    @contextmanager
    def opened(self, owner, timeout=1.0, cancel_event=None):
        deadline = time.monotonic() + timeout
        while not self.open(owner):
            delay = min(0.02, deadline - time.monotonic())
            if delay <= 0:
                raise ctypes.WinError(ctypes.get_last_error())
            if cancel_event is None:
                time.sleep(delay)
            elif cancel_event.wait(delay):
                raise InterruptedError("Clipboard wait cancelled")
        try:
            yield
        finally:
            self.close()

    def read_text(self):
        if not self.available(CF_UNICODETEXT):
            if self.count_formats():
                raise RuntimeError("Clipboard contains non-text data")
            return None
        handle = self.get_data(CF_UNICODETEXT)
        pointer = self.lock(handle) if handle else None
        if not pointer:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.wstring_at(pointer)
        finally:
            self.unlock(handle)

    def clear(self):
        if not self.empty():
            raise ctypes.WinError(ctypes.get_last_error())

    def write(self, format_id, payload):
        handle = self.alloc(GMEM_MOVEABLE, len(payload))
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            pointer = self.lock(handle)
            if not pointer:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                ctypes.memmove(pointer, payload, len(payload))
            finally:
                self.unlock(handle)
            if not self.set_data(format_id, handle):
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            self.free(handle)
            raise

    def write_text(self, value):
        self.write(CF_UNICODETEXT, (value + "\0").encode("utf-16-le"))

    def capture_copy_text(self, action_callback, timeout=0.8, cancel_event=None) -> str | None:
        started = time.monotonic()
        deadline = started + timeout
        owner = None
        clicked = sequence_changed = False
        result = "clipboard_setup_failed"
        try:
            if cancel_event is not None and cancel_event.is_set():
                result = "cancelled"
                return None
            try:
                with self.opened(None, timeout, cancel_event):
                    previous = self.read_text() if self.available(CF_UNICODETEXT) else None
                    previous_sequence = self.sequence()
            except InterruptedError:
                result = "cancelled"
                return None
            if previous is not None:
                owner = self.create_window(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, None, None)
            if cancel_event is not None and cancel_event.is_set():
                result = "cancelled"
                return None
            if time.monotonic() >= deadline:
                result = "clipboard_setup_timeout"
                return None
            # The clipboard can change while creating the temporary owner. Sample it at the click boundary.
            sequence = self.sequence()
            result = "copy_action_failed"
            action_callback()
            clicked = True
            result = "sequence_unchanged"
            while True:
                if self.sequence() != sequence:
                    sequence_changed = True
                    result = "no_readable_new_text"
                    try:
                        with self.opened(owner, 0):
                            if self.sequence() != sequence and self.available(CF_UNICODETEXT):
                                copied = self.read_text()
                                if owner and previous_sequence == sequence and copied is not None:
                                    with suppress(OSError):
                                        self.clear()
                                        self.write_text(previous)
                                if cancel_event is not None and cancel_event.is_set():
                                    result = "cancelled"
                                    return None
                                if time.monotonic() >= deadline:
                                    result = "copy_timeout"
                                    return None
                                result = "fresh_text"
                                return copied
                    except OSError:
                        # Battle.net or another application may still have the clipboard open.
                        pass
                delay = min(0.04, deadline - time.monotonic())
                if delay <= 0:
                    return None
                if cancel_event is None:
                    time.sleep(delay)
                elif cancel_event.wait(delay):
                    result = "cancelled"
                    return None
        finally:
            _battletag_log.info("clipboard copy_clicked=%s sequence_changed=%s result=%s elapsed_ms=%d",
                               clicked, sequence_changed, result, round((time.monotonic() - started) * 1000))
            if owner:
                self.destroy_window(owner)

    @contextmanager
    def temporary_text(self, value):
        # A message-only window owns the clipboard when EmptyClipboard runs.
        owner = self.create_window(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, None, None)
        if not owner:
            raise ctypes.WinError(ctypes.get_last_error())
        sequence = None
        try:
            with self.opened(owner):
                previous = self.read_text()
                exclusion = self.register_format("ExcludeClipboardContentFromMonitorProcessing")
                if not exclusion:
                    raise ctypes.WinError(ctypes.get_last_error())
                self.clear()
                try:
                    self.write(exclusion, b"\0")
                    self.write_text(value)
                finally:
                    sequence = self.sequence()
            yield
        finally:
            try:
                if sequence is not None:
                    with self.opened(owner):
                        # Preserve a new clipboard item copied during the paste.
                        if self.sequence() == sequence:
                            self.clear()
                            if previous is not None:
                                self.write_text(previous)
            finally:
                self.destroy_window(owner)
