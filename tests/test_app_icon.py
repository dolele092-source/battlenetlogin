import os
import sys
from shutil import copyfile
from struct import unpack_from

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSize
from PySide6.QtGui import QIcon, QImage
from PySide6.QtWidgets import QApplication, QDialog

from bnet_switcher.ui.main_window import MainWindow
from bnet_switcher.ui.resources import asset_path, load_app_icon


ICON_SIZES = [16, 24, 32, 48, 64, 128, 256]


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_app_icon_assets(app):
    png = QImage(str(asset_path("app_icon.png")))
    assert png.size() == QSize(256, 256)
    assert png.hasAlphaChannel()

    ico = asset_path("app_icon.ico").read_bytes()
    reserved, image_type, count = unpack_from("<HHH", ico)
    assert (reserved, image_type, count) == (0, 1, len(ICON_SIZES))
    sizes = []
    for index in range(count):
        width, height, _, _, planes, depth, length, offset = unpack_from("<BBBBHHII", ico, 6 + index * 16)
        width, height = width or 256, height or 256
        assert (planes, depth) == (1, 32)
        assert width == height
        assert 6 + count * 16 <= offset < offset + length <= len(ico)
        frame = QImage.fromData(ico[offset:offset + length], "PNG")
        assert frame.size() == QSize(width, height)
        assert frame.hasAlphaChannel()
        sizes.append(width)
    assert sizes == ICON_SIZES
    assert sorted(size.width() for size in QIcon(str(asset_path("app_icon.ico"))).availableSizes()) == ICON_SIZES


def test_window_and_dialog_icons(app):
    icon = load_app_icon()
    assert not icon.isNull()
    assert not icon.pixmap(16, 16).isNull()
    previous_icon = app.windowIcon()
    app.setWindowIcon(QIcon())
    window = MainWindow()
    try:
        assert not window.windowIcon().isNull()
        app.setWindowIcon(icon)
        assert not QDialog(window).windowIcon().pixmap(16, 16).isNull()
        assert QDialog().windowIcon().cacheKey() == icon.cacheKey()
    finally:
        window.close()
        app.setWindowIcon(previous_icon)


def test_frozen_asset_path_and_png_fallback(app, tmp_path, monkeypatch):
    bundled_assets = tmp_path / "bnet_switcher" / "assets"
    bundled_assets.mkdir(parents=True)
    for filename in ("app_icon.ico", "app_icon.png"):
        copyfile(asset_path(filename), bundled_assets / filename)

    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert asset_path("app_icon.ico") == bundled_assets / "app_icon.ico"
    assert sorted(size.width() for size in load_app_icon().availableSizes()) == ICON_SIZES
    (bundled_assets / "app_icon.ico").unlink()
    assert not load_app_icon().pixmap(16, 16).isNull()
