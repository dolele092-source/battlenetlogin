from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from bnet_switcher.core.win_clipboard import CF_UNICODETEXT, WinClipboard


class FakeClipboard(WinClipboard):
    def __init__(self, text):
        self.text = text
        self.version = 0
        self.destroyed = []

    def create_window(self, *_):
        return 100

    def destroy_window(self, owner):
        self.destroyed.append(owner)

    def opened(self, owner, timeout=1.0, cancel_event=None):
        assert owner in (None, 100)
        return nullcontext()

    def available(self, format_id):
        assert format_id == CF_UNICODETEXT
        return self.text is not None

    def read_text(self):
        return self.text

    def register_format(self, name):
        assert name == "ExcludeClipboardContentFromMonitorProcessing"
        return 123

    def sequence(self):
        return self.version

    def clear(self):
        self.write_text(None)

    def write(self, format_id, payload):
        assert format_id == 123
        self.version += 1

    def write_text(self, value):
        self.text = value
        self.version += 1


@pytest.mark.parametrize("previous", ["이전 텍스트", None])
def test_restores_previous_clipboard_on_paste_error(previous):
    clipboard = FakeClipboard(previous)
    with pytest.raises(RuntimeError, match="paste failed"):
        with clipboard.temporary_text("temporary"):
            assert clipboard.text == "temporary"
            raise RuntimeError("paste failed")
    assert clipboard.text == previous
    assert clipboard.destroyed == [100]


def test_preserves_clipboard_changed_by_another_app():
    clipboard = FakeClipboard("original")
    with clipboard.temporary_text("temporary"):
        clipboard.write_text("new content")
    assert clipboard.text == "new content"
    assert clipboard.destroyed == [100]


def test_capture_rejects_existing_tag_when_copy_does_not_change_sequence():
    clipboard = FakeClipboard("Previous#12345")
    click = Mock()
    assert clipboard.capture_copy_text(click, timeout=0.05) is None
    click.assert_called_once_with()
    assert clipboard.text == "Previous#12345" and clipboard.version == 0
    assert clipboard.destroyed == [100]


def test_capture_rejects_sequence_change_during_setup_before_copy(monkeypatch):
    clipboard = FakeClipboard("Previous#12345")

    def create_owner(*_):
        clipboard.write_text("FromOtherApp#54321")
        return 100

    monkeypatch.setattr(clipboard, "create_window", create_owner)
    click = Mock()
    assert clipboard.capture_copy_text(click, timeout=0.05) is None
    click.assert_called_once_with()
    assert clipboard.text == "FromOtherApp#54321" and clipboard.version == 1
    assert clipboard.destroyed == [100]


def test_capture_accepts_same_tag_when_copy_updates_sequence():
    clipboard = FakeClipboard("Player#12345")
    assert clipboard.capture_copy_text(lambda: clipboard.write_text("Player#12345")) == "Player#12345"
    assert clipboard.text == "Player#12345" and clipboard.version > 1
    assert clipboard.destroyed == [100]
