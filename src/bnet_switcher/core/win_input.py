"""Send keyboard and mouse events through the Windows input queue."""

import ctypes
from struct import iter_unpack


INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_BACK = 0x08
VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_ESCAPE = 0x1B
VK_A = 0x41

DWORD = ctypes.c_uint32
LONG = ctypes.c_int32
WORD = ctypes.c_uint16
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", LONG), ("dy", LONG), ("mouseData", DWORD), ("dwFlags", DWORD),
        ("time", DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", WORD), ("wScan", WORD), ("dwFlags", DWORD), ("time", DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", DWORD), ("wParamL", WORD), ("wParamH", WORD)]


class _InputData(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("data",)
    _fields_ = [("type", DWORD), ("data", _InputData)]


def _keyboard_event(vk=0, scan=0, flags=0):
    return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags))


def _send(events):
    if not events:
        return
    batch = (INPUT * len(events))(*events)
    send_input = ctypes.WinDLL("user32", use_last_error=True).SendInput
    send_input.argtypes = (ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int)
    send_input.restype = ctypes.c_uint
    ctypes.set_last_error(0)
    inserted = send_input(len(batch), batch, ctypes.sizeof(INPUT))
    if inserted != len(batch):
        raise OSError(ctypes.get_last_error(), f"SendInput accepted {inserted} of {len(batch)} input events")


def clear_text():
    _send([
        _keyboard_event(vk=VK_CONTROL),
        _keyboard_event(vk=VK_A),
        _keyboard_event(vk=VK_A, flags=KEYEVENTF_KEYUP),
        _keyboard_event(vk=VK_CONTROL, flags=KEYEVENTF_KEYUP),
        _keyboard_event(vk=VK_BACK),
        _keyboard_event(vk=VK_BACK, flags=KEYEVENTF_KEYUP),
    ])


def type_unicode(text):
    events = []
    for (code_unit,) in iter_unpack("<H", text.encode("utf-16-le")):
        events.append(_keyboard_event(scan=code_unit, flags=KEYEVENTF_UNICODE))
        events.append(_keyboard_event(scan=code_unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
    _send(events)


def press_key(vk):
    _send([_keyboard_event(vk=vk), _keyboard_event(vk=vk, flags=KEYEVENTF_KEYUP)])


def click_screen(x, y):
    set_cursor_pos = ctypes.WinDLL("user32", use_last_error=True).SetCursorPos
    set_cursor_pos.argtypes = (ctypes.c_int, ctypes.c_int)
    set_cursor_pos.restype = ctypes.c_int
    if not set_cursor_pos(x, y):
        raise ctypes.WinError(ctypes.get_last_error())
    _send([
        INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN)),
        INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP)),
    ])
