# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

project_root = Path(SPECPATH).resolve()
hidden_imports = collect_submodules("bnet_switcher") + [
    "pywinauto.controls.uia_controls", "psutil", "win32com", "win32com.client",
    "pythoncom", "pywintypes", "openpyxl",
] + collect_submodules("msoffcrypto")

excluded_qt_modules = [
    "PySide6.QtQuick", "PySide6.QtQuickControls2", "PySide6.QtQuickWidgets",
    "PySide6.QtQuick3D", "PySide6.QtQml", "PySide6.QtPdf", "PySide6.QtPdfWidgets",
    "PySide6.QtNetwork", "PySide6.QtVirtualKeyboard", "PySide6.QtWebEngine", "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineQuick", "PySide6.QtWebEngineWidgets",
]
excluded_qt_binaries = {
    "opengl32sw.dll", "qt6network.dll", "qt6virtualkeyboard.dll", "qtvirtualkeyboardplugin.dll",
}
excluded_qt_dll_prefixes = ("qt6quick", "qt6qml", "qt6pdf", "qt6webengine")


def uses_excluded_qt_module(entry):
    name = Path(entry[0]).name.casefold()
    return name in excluded_qt_binaries or (name.endswith(".dll") and name.startswith(excluded_qt_dll_prefixes))

a = Analysis(
    [str(project_root / "src" / "bnet_switcher" / "main.py")],
    pathex=[str(project_root / "src")],
    binaries=[],
    datas=[
        ('src/bnet_switcher/assets/app_icon.ico', 'bnet_switcher/assets'),
        ('src/bnet_switcher/assets/app_icon.png', 'bnet_switcher/assets'),
    ],
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excluded_qt_modules,
    noarchive=False,
    optimize=0,
)
# Qt hooks can still collect DLLs via optional plugins.
a.binaries = [entry for entry in a.binaries if not uses_excluded_qt_module(entry)]
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='BattleNetLoginSwitcher',
    icon='src/bnet_switcher/assets/app_icon.ico',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
