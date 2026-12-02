import time

import psutil


def is_battlenet_process(name: str, exe_path: str) -> bool:
    return name.casefold() in {"battle.net.exe", "agent.exe"} and "battle.net" in exe_path.casefold()


def _matching_processes():
    found = []
    for process in psutil.process_iter(["name", "exe"]):
        try:
            if is_battlenet_process(process.info.get("name") or "", process.info.get("exe") or ""):
                found.append(process)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return found


def is_battlenet_running() -> bool:
    return bool(_matching_processes())


def close_battlenet(timeout: float = 20.0) -> bool:
    processes = _matching_processes()
    for process in processes:
        try:
            process.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    _, alive = psutil.wait_procs(processes, timeout=max(0.0, timeout))
    for process in alive:
        try:
            process.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    if alive:
        _, still_alive = psutil.wait_procs(alive, timeout=2.0)
        return not still_alive
    return True
