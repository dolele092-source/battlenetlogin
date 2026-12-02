import os
from pathlib import Path


def roaming_bnet_dir() -> Path:
    return Path(os.environ.get("APPDATA", Path.home() / "AppData/Roaming")) / "Battle.net"


def local_bnet_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "Battle.net"


def detect_install_dir(override: str = "") -> Path | None:
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override).expanduser())
    if os.name == "nt":
        try:
            import winreg
            key_path = r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\Battle.net"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
                candidates.append(Path(winreg.QueryValueEx(key, "InstallLocation")[0]))
        except (ImportError, OSError, ValueError):
            pass
    candidates.extend([
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Battle.net",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Battle.net",
    ])
    for candidate in candidates:
        if (candidate / "Battle.net.exe").is_file():
            return candidate
    return None
