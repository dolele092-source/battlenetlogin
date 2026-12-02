import ctypes
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bnet_switcher.core import win_input


@pytest.fixture
def send_input(monkeypatch):
    def assert_size(count, batch, size):
        assert count == len(batch)
        assert size == ctypes.sizeof(win_input.INPUT)
        return count

    send = Mock(side_effect=assert_size)
    dll = Mock(return_value=SimpleNamespace(SendInput=send))
    monkeypatch.setattr(ctypes, "WinDLL", dll, raising=False)
    monkeypatch.setattr(ctypes, "set_last_error", Mock(), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    return send


def test_input_size_matches_windows_abi():
    is_64_bit = ctypes.sizeof(ctypes.c_void_p) == 8
    assert ctypes.sizeof(win_input.INPUT) == (40 if is_64_bit else 28)
    assert win_input.INPUT.ki.offset == (8 if is_64_bit else 4)


SYMBOLS = "!@#$%^&*()-_=+[]{}|;:'\",.<>?/"


@pytest.mark.parametrize(("text", "code_units"), [
    ("Abc1234", tuple(map(ord, "Abc1234"))),
    (SYMBOLS, tuple(map(ord, SYMBOLS))),
    ("한글é🙂", (0xD55C, 0xAE00, 0x00E9, 0xD83D, 0xDE42)),
])
def test_unicode_input_uses_vk_zero_and_utf16_down_up_pairs(send_input, text, code_units):
    win_input.type_unicode(text)
    send_input.assert_called_once()
    count, batch, _ = send_input.call_args.args
    assert count == 2 * len(code_units)
    for index, code_unit in enumerate(code_units):
        down, up = batch[2 * index : 2 * index + 2]
        assert down.type == up.type == win_input.INPUT_KEYBOARD
        assert down.ki.wVk == up.ki.wVk == 0
        assert down.ki.wScan == up.ki.wScan == code_unit
        assert down.ki.dwFlags == 0x0004
        assert up.ki.dwFlags == 0x0004 | 0x0002


def test_clear_and_submit_use_virtual_keys(send_input):
    win_input.clear_text()
    win_input.press_key(win_input.VK_RETURN)
    clear, submit = (call.args[1] for call in send_input.call_args_list)
    assert all(event.type == win_input.INPUT_KEYBOARD and event.ki.wScan == 0 for event in [*clear, *submit])
    assert [(event.ki.wVk, event.ki.dwFlags) for event in clear] == [
        (0x11, 0), (0x41, 0), (0x41, 2), (0x11, 2), (0x08, 0), (0x08, 2),
    ]
    assert [(event.ki.wVk, event.ki.dwFlags) for event in submit] == [(0x0D, 0), (0x0D, 2)]


@pytest.mark.parametrize("inserted", [0, 1])
def test_send_input_rejects_incomplete_batches_without_replaying_events(send_input, inserted):
    send_input.side_effect = None
    send_input.return_value = inserted
    with pytest.raises(OSError, match=f"accepted {inserted} of 2 input events") as error:
        win_input.type_unicode("A")
    assert error.value.errno == 5
    send_input.assert_called_once()


def test_click_screen_sets_cursor_and_sends_left_button_down_and_up(send_input):
    set_cursor = Mock(return_value=1)
    ctypes.WinDLL.return_value.SetCursorPos = set_cursor
    win_input.click_screen(-192, 81)
    set_cursor.assert_called_once_with(-192, 81)
    _, batch, _ = send_input.call_args.args
    assert [(event.type, event.mi.dwFlags) for event in batch] == [(0, 0x0002), (0, 0x0004)]
