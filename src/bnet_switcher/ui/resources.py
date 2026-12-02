import sys
from pathlib import Path

from PySide6.QtGui import QIcon


def asset_path(filename: str) -> Path:
    bundle_root = getattr(sys, "_MEIPASS", None)
    package_dir = Path(bundle_root) / "bnet_switcher" if bundle_root else Path(__file__).resolve().parents[1]
    return package_dir / "assets" / filename


def load_app_icon() -> QIcon:
    icon = QIcon(str(asset_path("app_icon.ico")))
    if icon.availableSizes():
        return icon
    return QIcon(str(asset_path("app_icon.png")))
