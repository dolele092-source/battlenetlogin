from unittest.mock import Mock, call

from bnet_switcher.core import process_manager
from bnet_switcher.core.process_manager import is_battlenet_process


def test_process_match_is_strict():
    assert is_battlenet_process("Battle.net.exe", r"C:\Program Files (x86)\Battle.net\Battle.net.exe")
    assert is_battlenet_process("Agent.exe", r"C:\Program Files (x86)\Battle.net\Agent.exe")
    assert not is_battlenet_process("HNetCom.Agent", r"C:\Tools\HNetCom.Agent.exe")
    assert not is_battlenet_process("lghub_agent", r"C:\Logitech\lghub_agent.exe")
    assert not is_battlenet_process("Agent.exe", r"C:\Other\Agent.exe")


def test_close_battlenet_succeeds_when_already_stopped(monkeypatch):
    monkeypatch.setattr(process_manager, "_matching_processes", lambda: [])
    assert process_manager.close_battlenet()


def test_close_battlenet_waits_for_background_process_without_a_window(monkeypatch):
    process = Mock()
    wait = Mock(side_effect=[([], [process]), ([process], [])])
    monkeypatch.setattr(process_manager, "_matching_processes", lambda: [process])
    monkeypatch.setattr(process_manager.psutil, "wait_procs", wait)
    assert process_manager.close_battlenet(timeout=1)
    assert process.mock_calls == [call.terminate(), call.kill()]
    assert wait.call_args_list == [call([process], timeout=1), call([process], timeout=2.0)]
