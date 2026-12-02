import sys
import threading
from collections import deque
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from bnet_switcher.core import auto_login, win_clipboard, win_input
from bnet_switcher.core.auto_login import (
    AutoLoginService,
    CONTINUE_LABELS,
    LOGIN_LABELS,
    LoginScreen,
    WinUIALoginDriver,
    WindowKind,
    WindowState,
    classify_window,
    detect_login_screen,
    parse_battletag,
    select_labeled_control,
)
from bnet_switcher.core.models import Account, AppSettings
from bnet_switcher.core.store import AccountStore


class FakeStore:
    def __init__(self, account=None):
        self.account = account
        self.settings = AppSettings(auto_backup_active_session=False, login_timeout_sec=0)
        self.logged = []

    def load_settings(self): return self.settings
    def get_account(self, account_id): return None
    def get_password(self, account): return "secret"
    def mark_login(self, account_id): self.logged.append(account_id)
    def mark_session_saved(self, account_id): pass
    def save_settings(self, settings): self.settings = settings


class FakeSessions:
    def __init__(self, has=False): self.has = has; self.restored = []; self.cleared = 0; self.edits=[]; self.saved=[]
    def has_snapshot(self, account_id): return self.has
    def restore_session_snapshot(self, account_id): self.restored.append(account_id); return True
    def clear_live_auth_state(self): self.cleared += 1
    def edit_battle_net_config(self, email, auto_login): self.edits.append((email, auto_login))
    def save_session_snapshot(self, account_id, email): self.saved.append((account_id,email))


class FakeDriver:
    def __init__(self, states, fill=True): self.states=list(states); self.fill=fill; self.filled=[]
    def inspect(self): return self.states.pop(0) if len(self.states)>1 else self.states[0]
    def fill_credentials(self, email, password, keep_logged_in=True, cancel_event=None): self.filled.append((email,password)); return self.fill


def service(tmp_path, monkeypatch, states, has=False):
    account=Account.create("A", "a@example.com")
    store=FakeStore(account)
    sessions=FakeSessions(has)
    driver=FakeDriver(states)
    launched=[]
    svc=AutoLoginService(store,sessions,driver,process_closer=lambda:True,launcher=lambda path:launched.append(path))
    # Avoid live path detection; launcher path is otherwise validated.
    monkeypatch.setattr(auto_login, "detect_install_dir", lambda override="": tmp_path)
    (tmp_path/"Battle.net.exe").touch(exist_ok=True)
    return svc,account,store,sessions,driver,launched


def test_direct_session_login(tmp_path, monkeypatch):
    svc,account,store,sessions,driver,_=service(tmp_path,monkeypatch,[WindowState(WindowKind.MAIN_APP)],True)
    ok,message=svc.switch_account(account)
    assert ok
    assert sessions.restored == [account.id]
    assert store.logged == [account.id]


def test_switch_submits_credentials(tmp_path, monkeypatch):
    states = [WindowState(WindowKind.LOGIN), WindowState(WindowKind.MAIN_APP)]
    svc, account, _, _, driver, _ = service(tmp_path, monkeypatch, states)
    ok, _ = svc.switch_account(account, timeout=1)
    assert ok and driver.filled == [(account.email, "secret")]


def test_switch_waits_for_main_app_after_submitting(tmp_path, monkeypatch):
    states = [
        WindowState(WindowKind.LOGIN),  # Initial login form.
        WindowState(WindowKind.LOGIN),
        WindowState(WindowKind.LOGIN),
        WindowState(WindowKind.LOGIN),
        WindowState(WindowKind.MAIN_APP),
    ]
    svc, account, store, _, driver, _ = service(tmp_path, monkeypatch, states)
    assert svc.switch_account(account, timeout=2) == (True, "로그인 완료!")
    assert driver.filled == [(account.email, "secret")]
    assert store.logged == [account.id]


def test_verification_pauses_without_filling(tmp_path, monkeypatch):
    verify=WindowState(WindowKind.VERIFICATION_REQUIRED,"인증기 승인 또는 보안 확인을 직접 완료해 주세요.")
    svc,account,_,_,driver,_=service(tmp_path,monkeypatch,[verify])
    ok,message=svc.switch_account(account)
    assert not ok and not driver.filled


def test_fill_open_login_window(tmp_path, monkeypatch):
    svc,account,_,_,driver,_=service(tmp_path,monkeypatch,[WindowState(WindowKind.LOGIN)])
    ok,_=svc.fill_open_login_window(account)
    assert ok and driver.filled == [(account.email,"secret")]


@pytest.mark.parametrize(("action", "kwargs"), [
    ("switch_account", {}),
    ("switch_account", {"force_relogin": True}),
    ("fill_open_login_window", {}),
    ("extract_battletag_from_open_window", {}),
])
def test_excluded_account_is_rejected_before_touching_battlenet(action, kwargs):
    store, sessions, driver, closer, launcher, status = (Mock() for _ in range(6))
    svc = AutoLoginService(store, sessions, driver, closer, launcher, status)
    account = Account.create("Excluded", "excluded@example.com", encrypted_password="encrypted", excluded=True)
    assert getattr(svc, action)(account, **kwargs) == (
        False, "제외로 설정된 계정입니다. 제외 체크를 해제한 뒤 다시 시도해 주세요.",
    )
    assert not (store.mock_calls or sessions.mock_calls or driver.mock_calls)
    closer.assert_not_called()
    launcher.assert_not_called()
    status.assert_not_called()


def test_cancel_is_supported():
    svc=AutoLoginService(FakeStore(),FakeSessions(),FakeDriver([WindowState(WindowKind.NONE)]))
    svc.cancel()
    assert svc.cancel_event.is_set()


def test_main_window_with_search_edit_is_not_login():
    state = classify_window("Battle.net", "게임 검색", [{"type":"Edit", "name":"게임 검색", "password":False}])
    assert state.kind == WindowKind.MAIN_APP


@pytest.mark.parametrize("size", [None, (400, 650), (1100, 490), (1200, 800)])
@pytest.mark.parametrize("texts", [[], ["Connecting…", "Signing in…"], ["게임과 친구를 만나보세요", "Play your favorite games"]])
def test_battlenet_title_without_main_app_cues_does_not_signal_login_success(size, texts):
    assert classify_window("Battle.net", texts, [], size).kind == WindowKind.NONE


@pytest.mark.parametrize("labels", [
    ["게임", "플레이", "오프라인으로 표시", "게임 검색"],
    ["Home", "Games", "Shop", "Play", "Friends", "Social", "Chats and Groups"],
])
def test_main_app_navigation_is_positive_evidence_even_for_a_compact_window(labels):
    controls = [{"type": "Button", "name": label} for label in labels]
    assert classify_window("Battle.net", [], controls, (400, 650)).kind == WindowKind.MAIN_APP
    assert classify_window("Battle.net", labels, [], (1200, 800)).kind == WindowKind.MAIN_APP


@pytest.mark.parametrize("presence", ["오프라인으로 표시", "Online", "Away"])
def test_presence_without_navigation_requires_full_size_and_no_login_cues(presence):
    assert classify_window("Battle.net", [presence], [], (400, 650)).kind == WindowKind.NONE
    assert classify_window("Battle.net", [presence], [], (1000, 500)).kind == WindowKind.NONE
    assert classify_window("Battle.net", [presence], [], (1000, 700)).kind == WindowKind.MAIN_APP
    state = classify_window("Battle.net", [presence, "Welcome back"], [], (1000, 700))
    assert state.kind == WindowKind.LOGIN
    assert not state.login_ready


def test_direct_login_tracks_active_account(tmp_path, monkeypatch):
    svc, account, store, _, _, _ = service(tmp_path, monkeypatch, [WindowState(WindowKind.MAIN_APP)], True)
    # login_timeout_sec=0 must still inspect once.
    assert svc.switch_account(account, timeout=0)[0]
    assert store.settings.last_active_account_id == account.id


EMAIL_HEADING = "로그인 또는 회원 가입"
WELCOME_HEADING = "돌아오신 걸 환영합니다"
PRIVACY_COPY = "계속하여 당사 개인정보 처리방침 내용을 확인합니다."
KEEP_LOGGED_IN = "로그인 상태 유지하기"
TARGET = "player@example.com"
OLD_EMAIL = "previous@example.com"
PASSWORD = "secret"


@pytest.mark.parametrize(("texts", "controls", "expected"), [
    ([EMAIL_HEADING, "이메일을 잊어버리셨습니까?", "계속", PRIVACY_COPY],
     [{"type": "Edit"}, {"type": "Button", "name": "계속"}], LoginScreen.EMAIL),
    ([WELCOME_HEADING, OLD_EMAIL, "계정 전환", "비밀번호", "로그인", KEEP_LOGGED_IN, "패스키 사용"],
     [{"type": "Edit", "name": "비밀번호"}], LoginScreen.PASSWORD),
    ([WELCOME_HEADING, TARGET, "계정 전환", "비밀번호", "로그인", KEEP_LOGGED_IN, "패스키 사용"],
     [{"type": "Edit", "name": "비밀번호"}], LoginScreen.PASSWORD),
])
def test_korean_login_screens_classify_with_plain_battlenet_title(texts, controls, expected):
    assert classify_window("Battle.net", texts, controls).kind == WindowKind.LOGIN
    assert detect_login_screen(texts, controls) == expected


@pytest.mark.parametrize("text", [EMAIL_HEADING, WELCOME_HEADING, "계정 전환", "패스키 사용", "Switch account", "Welcome back"])
def test_login_cues_classify_without_edit_metadata(text):
    assert classify_window("Battle.net", text, []).kind == WindowKind.LOGIN


@pytest.mark.parametrize(("text", "password_info"), [
    ("", {"is_password": True}),
    ("", {"name": "암호"}),
    ("", {"placeholder": "비밀번호"}),
    ("", {"automation_id": "accountPasswordInput"}),
    (WELCOME_HEADING, {}),
    ("Switch account", {}),
])
def test_password_screen_identifies_unlabeled_edit_from_uia_or_screen_context(text, password_info):
    assert detect_login_screen(text, [{"type": "Edit", **password_info}]) == LoginScreen.PASSWORD


@pytest.mark.parametrize(("labels", "distractors", "label"), [
    (CONTINUE_LABELS, [PRIVACY_COPY], "  계속 "),
    (LOGIN_LABELS, [EMAIL_HEADING, KEEP_LOGGED_IN, "패스키 사용"], " 로그인  "),
    (CONTINUE_LABELS, ["Continue to our privacy policy"], "  CoNTinue "),
    (LOGIN_LABELS, ["Log in or create an account", "Use passkey"], " SIGN   IN "),
])
def test_exact_button_preferred_over_distractors_and_matching_hyperlink(labels, distractors, label):
    controls = [{"type": "Button", "name": text} for text in distractors]
    assert select_labeled_control(controls, labels, ("Button", "Hyperlink")) is None
    controls.extend([{"type": "Hyperlink", "name": label}, {"type": "Button", "name": label}])
    assert select_labeled_control(controls, labels, ("Button", "Hyperlink")) == len(controls) - 1


@pytest.mark.parametrize("prompt", ["보안 코드를 입력하세요", "인증기 승인", "2단계 인증", "CAPTCHA", "Verify that you are human"])
def test_verification_overrides_login_controls(prompt):
    controls = [{"type": "Edit", "password": True}, {"type": "Button", "name": "로그인"}]
    assert classify_window("Battle.net 로그인", prompt, controls).kind == WindowKind.VERIFICATION_REQUIRED
    assert detect_login_screen(prompt, controls) == LoginScreen.VERIFICATION


class FakeControl:
    def __init__(self, tree, kind, name, *, value="", on_click=None, on_enter=None, visible=True,
                 enabled=True, password=False, automation_id="", help_text="", checked=False, bounds=None):
        self.tree = tree
        self.name = name
        self.value = value
        self.on_click = on_click
        self.on_enter = on_enter
        self.visible = visible
        self.enabled = enabled
        self.checked = checked
        self.bounds = bounds
        self.element_info = SimpleNamespace(
            control_type=kind, name=name, automation_id=automation_id,
            element=SimpleNamespace(CurrentIsPassword=password, CurrentHelpText=help_text),
        )

    def is_visible(self):
        return self.visible

    def is_enabled(self):
        return self.enabled

    def window_text(self):
        return self.name

    def rectangle(self):
        return screen_rect(*(self.bounds or (0, 0, 50, 20)))

    def get_value(self):
        return self.value

    def set_focus(self):
        self.tree.focused_control = self

    def click_input(self, *, use_log=True):
        if use_log:
            self.window_text()
        self.tree.events.append(("click", self.name))
        self.set_focus()
        if self.on_click:
            self.on_click()

    def get_toggle_state(self):
        return int(self.checked)

    def toggle(self):
        self.tree.events.append(("toggle", self.name))
        self.checked = not self.checked


def screen_rect(left, top, width, height):
    return SimpleNamespace(left=left, top=top, right=left + width, bottom=top + height,
                           width=lambda: width, height=lambda: height)


class FakeLoginWindow:
    def __init__(self, tree, *, pid=42, handle=123, title="Battle.net", visible=True, size=(400, 600), origin=(0, 0)):
        self.tree = tree
        self.pid = pid
        self.handle = handle
        self.title = title
        self.visible = visible
        self.size = size
        self.origin = origin
        self.scans = 0

    def process_id(self):
        return self.pid

    def window_text(self):
        return self.title

    def is_visible(self):
        return self.visible

    def rectangle(self):
        return screen_rect(*self.origin, *self.size)

    def descendants(self):
        self.scans += 1
        return self.tree.controls

    def children(self):
        return self.tree.controls

    def set_focus(self):
        self.tree.focus_attempts.append(self.handle)
        self.tree.foreground = self.handle


class FakeLoginTree:
    def __init__(self):
        self.controls = []
        self.events = []
        self.focus_attempts = []
        self.focused_control = None
        self.foreground = 0
        self.window = FakeLoginWindow(self)
        self.windows = [self.window]
        self.processes = [SimpleNamespace(pid=self.window.pid, info={"name": "Battle.net.exe"})]
        self.user32 = SimpleNamespace(
            GetForegroundWindow=Mock(side_effect=lambda: self.foreground),
            IsIconic=Mock(return_value=False),
            ShowWindow=Mock(),
            SetForegroundWindow=Mock(),
        )

    def control(self, kind, name, **kwargs):
        return FakeControl(self, kind, name, **kwargs)

    def email_step(self, *, on_continue=None, include_button=True):
        def advance():
            if on_continue:
                on_continue()
            else:
                self.password_step(self.email_edit.value)

        self.email_edit = self.control("Edit", "이메일", value=OLD_EMAIL, on_enter=advance)
        self.controls = [self.control("Text", EMAIL_HEADING), self.email_edit, self.control("Text", PRIVACY_COPY)]
        if include_button:
            self.controls.append(self.control("Button", "계속", on_click=advance))

    def password_step(self, email, *, checked=False, on_switch=None, switch_kind="Hyperlink"):
        self.password_edit = self.control("Edit", "비밀번호", password=True)
        self.keep_logged_in = self.control("CheckBox", KEEP_LOGGED_IN, checked=checked)
        self.controls = [
            self.control("Text", WELCOME_HEADING),
            self.control("Text", email),
            self.control(switch_kind, "계정 전환", on_click=on_switch or self.email_step),
            self.password_edit,
            self.control("Hyperlink", "암호를 잊어버리셨습니까?"),
            self.keep_logged_in,
            self.control("Button", "패스키 사용"),
            self.control("Button", "로그인"),
        ]

    def clear_text(self):
        control = self.focused_control
        self.events.append(("clear", control.name))
        control.value = ""

    def type_unicode(self, value):
        control = self.focused_control
        self.events.append(("type", control.name, value))
        control.value += value

    def press_key(self, vk):
        if vk == win_input.VK_ESCAPE:
            self.events.append(("escape", self.foreground))
            return
        assert vk == win_input.VK_RETURN
        control = self.focused_control
        self.events.append(("enter", control.name))
        if control.on_enter:
            control.on_enter()

    def desktop(self, *, backend):
        assert backend == "uia"
        return SimpleNamespace(windows=lambda: self.windows)


@pytest.fixture
def login_tree(monkeypatch):
    tree = FakeLoginTree()
    monkeypatch.setitem(sys.modules, "pywinauto", SimpleNamespace(Desktop=tree.desktop))
    monkeypatch.setattr(auto_login.psutil, "process_iter", lambda attrs: iter(tree.processes))
    monkeypatch.setattr(auto_login.ctypes, "windll", SimpleNamespace(user32=tree.user32), raising=False)
    monotonic = auto_login.time.monotonic
    monkeypatch.setattr(auto_login, "time", SimpleNamespace(sleep=Mock(), monotonic=monotonic))
    monkeypatch.setattr(win_input, "clear_text", tree.clear_text)
    monkeypatch.setattr(win_input, "type_unicode", tree.type_unicode)
    monkeypatch.setattr(win_input, "press_key", tree.press_key)
    return tree


def edit_events(name, value):
    return [("click", name), ("clear", name), ("type", name, value)]


def test_email_screen_replaces_previous_email_and_submits_password(login_tree):
    login_tree.email_step()
    previous_edit = login_tree.email_edit
    assert WinUIALoginDriver().fill_credentials(TARGET, PASSWORD)
    assert previous_edit.value == TARGET
    assert login_tree.password_edit.value == PASSWORD
    assert login_tree.keep_logged_in.checked
    assert login_tree.events == [
        *edit_events("이메일", TARGET), ("click", "계속"), *edit_events("비밀번호", PASSWORD),
        ("toggle", KEEP_LOGGED_IN), ("click", "로그인"),
    ]


@pytest.mark.parametrize("switch_kind", ["Hyperlink", "Button", "Text", "Custom"])
def test_fill_open_login_window_switches_from_different_account(login_tree, switch_kind):
    login_tree.password_step(f"old-{TARGET}", switch_kind=switch_kind)
    wrong_account_password = login_tree.password_edit
    account = Account.create("Player", TARGET)
    svc = AutoLoginService(FakeStore(account), FakeSessions(), WinUIALoginDriver())
    assert svc.fill_open_login_window(account, timeout=0) == (True, "로그인 정보를 입력했습니다.")
    assert wrong_account_password.value == ""
    assert login_tree.email_edit.value == TARGET
    assert login_tree.password_edit.value == PASSWORD
    assert login_tree.events == [
        ("click", "계정 전환"), *edit_events("이메일", TARGET), ("click", "계속"), *edit_events("비밀번호", PASSWORD),
        ("toggle", KEEP_LOGGED_IN), ("click", "로그인"),
    ]


@pytest.mark.parametrize(("address", "checked", "keep_logged_in"), [(TARGET, True, True), ("human@example.com", False, False)])
def test_password_screen_for_target_skips_switch_and_preserves_checkbox(login_tree, address, checked, keep_logged_in):
    login_tree.password_step(address.upper(), checked=checked)
    assert WinUIALoginDriver().fill_credentials(address, PASSWORD, keep_logged_in=keep_logged_in)
    assert login_tree.password_edit.value == PASSWORD
    assert login_tree.keep_logged_in.checked == checked
    assert login_tree.events == [*edit_events("비밀번호", PASSWORD), ("click", "로그인")]


def test_combined_screen_fills_both_fields(login_tree):
    login_tree.password_step(TARGET)
    email_edit = login_tree.control("Edit", "", value=OLD_EMAIL, automation_id="accountEmail")
    login_tree.controls.insert(0, email_edit)
    assert WinUIALoginDriver().fill_credentials(TARGET, PASSWORD, keep_logged_in=False)
    assert email_edit.value == TARGET
    assert login_tree.password_edit.value == PASSWORD
    assert login_tree.events == [*edit_events("", TARGET), *edit_events("비밀번호", PASSWORD), ("click", "로그인")]


@pytest.mark.parametrize("after_switch", [False, True])
def test_verification_during_transition_stops_without_password_and_notifies_service(login_tree, after_switch):
    def verification():
        login_tree.password_step(TARGET)
        login_tree.controls.append(login_tree.control("Text", "보안 코드 / CAPTCHA"))

    if after_switch:
        login_tree.password_step(OLD_EMAIL, on_switch=verification)
    else:
        login_tree.email_step(on_continue=verification)
    account = Account.create("Player", TARGET)
    svc = AutoLoginService(FakeStore(account), FakeSessions(), WinUIALoginDriver())
    assert svc.fill_open_login_window(account, timeout=0) == (False, auto_login.VERIFICATION_MESSAGE)
    assert login_tree.password_edit.value == ""
    assert login_tree.events == (
        [("click", "계정 전환")] if after_switch else [*edit_events("이메일", TARGET), ("click", "계속")]
    )
    assert all(call.args[0] < 0.15 for call in auto_login.time.sleep.call_args_list)


def test_cancellation_interrupts_polling(login_tree):
    event = threading.Event()

    def cancel_wait(delay):
        assert 0 < delay <= 0.15
        event.set()
        return True

    event.wait = Mock(side_effect=cancel_wait)
    login_tree.email_step(on_continue=lambda: None)
    assert not WinUIALoginDriver().fill_credentials(TARGET, PASSWORD, cancel_event=event)
    event.wait.assert_called_once()
    assert login_tree.events == [*edit_events("이메일", TARGET), ("click", "계속")]


@pytest.mark.parametrize("include_button", [False, True])
def test_continue_falls_back_to_enter_when_primary_button_cannot_be_clicked(login_tree, include_button):
    login_tree.email_step(include_button=include_button)
    if include_button:
        login_tree.controls[-1].click_input = Mock(side_effect=RuntimeError("not clickable"))
    assert WinUIALoginDriver().fill_credentials(TARGET, PASSWORD, keep_logged_in=False)
    assert login_tree.events == [
        *edit_events("이메일", TARGET), ("enter", "이메일"), *edit_events("비밀번호", PASSWORD), ("click", "로그인"),
    ]


def test_email_entry_retries_once_if_first_input_leaves_field_empty(login_tree, monkeypatch):
    login_tree.email_step()
    email_edit = login_tree.email_edit
    send_text = Mock(side_effect=lambda value: None if send_text.call_count == 1 else login_tree.type_unicode(value))
    monkeypatch.setattr(win_input, "type_unicode", send_text)
    assert WinUIALoginDriver().fill_credentials(TARGET, PASSWORD)
    assert email_edit.value == TARGET
    assert login_tree.events[:6] == [
        ("click", "이메일"), ("clear", "이메일"), *edit_events("이메일", TARGET), ("click", "계속"),
    ]


@pytest.mark.parametrize("masked", ["", "••••••••"])
def test_masked_password_is_typed_once_without_readback_or_clipboard(login_tree, monkeypatch, masked):
    login_tree.password_step(TARGET)
    edit = login_tree.password_edit
    edit.value = "stale"
    edit.get_value = Mock(return_value=masked)
    edit.window_text = Mock(return_value=masked)
    edit.set_edit_text = Mock()
    clipboard = Mock(side_effect=RuntimeError("Clipboard contains non-text data"))
    monkeypatch.setattr(auto_login, "WinClipboard", clipboard, raising=False)
    monkeypatch.setattr(win_clipboard, "WinClipboard", clipboard)
    password = "Abc!@#1234한🙂"

    assert WinUIALoginDriver().fill_credentials(TARGET, password, keep_logged_in=False)
    assert edit.value == password
    assert login_tree.events == [*edit_events("비밀번호", password), ("click", "로그인")]
    edit.get_value.assert_not_called()
    edit.window_text.assert_not_called()
    edit.set_edit_text.assert_not_called()
    clipboard.assert_not_called()


def test_set_text_requires_foreground_before_clicking(login_tree):
    login_tree.password_step(TARGET)
    driver = WinUIALoginDriver()
    with pytest.raises(RuntimeError, match="not foreground"):
        driver._set_text(login_tree.password_edit, PASSWORD, login_tree.window.handle, is_password=True)
    assert login_tree.events == []


def test_losing_foreground_after_input_click_stops_clear_and_type(login_tree):
    login_tree.password_step(TARGET)
    login_tree.password_edit.on_click = lambda: setattr(login_tree, "foreground", 456)
    assert not WinUIALoginDriver().fill_credentials(TARGET, PASSWORD)
    assert login_tree.events == [("click", "비밀번호")]


def test_losing_foreground_after_clear_stops_password_input(login_tree, monkeypatch):
    login_tree.password_step(TARGET)

    def clear_and_lose_focus():
        login_tree.clear_text()
        login_tree.foreground = 456

    monkeypatch.setattr(win_input, "clear_text", clear_and_lose_focus)
    assert not WinUIALoginDriver().fill_credentials(TARGET, PASSWORD)
    assert login_tree.events == [("click", "비밀번호"), ("clear", "비밀번호")]


def test_unreadable_keep_logged_in_state_does_not_block_submit(login_tree):
    login_tree.password_step(TARGET)
    login_tree.keep_logged_in.get_toggle_state = Mock(side_effect=RuntimeError("no UIA Toggle pattern"))
    assert WinUIALoginDriver().fill_credentials(TARGET, PASSWORD)
    assert login_tree.events == [*edit_events("비밀번호", PASSWORD), ("click", "로그인")]


def test_password_submit_falls_back_to_enter_when_click_fails(login_tree):
    login_tree.password_step(TARGET)
    submit = login_tree.controls[-1]
    submit.click_input = Mock(side_effect=RuntimeError("not clickable"))
    assert WinUIALoginDriver().fill_credentials(TARGET, PASSWORD)
    assert login_tree.events == [*edit_events("비밀번호", PASSWORD), ("toggle", KEEP_LOGGED_IN), ("enter", "비밀번호")]


def test_password_submit_skips_enter_fallback_when_focus_is_lost(login_tree):
    login_tree.password_step(TARGET)

    def click_fails_and_loses_focus():
        login_tree.foreground = 456
        raise RuntimeError("not clickable")

    login_tree.controls[-1].on_click = click_fails_and_loses_focus
    assert not WinUIALoginDriver().fill_credentials(TARGET, PASSWORD, keep_logged_in=False)
    assert login_tree.events == [*edit_events("비밀번호", PASSWORD), ("click", "로그인")]


def test_foreground_restores_minimized_window_and_retries_focus(login_tree):
    login_tree.password_step(TARGET)
    hwnd = login_tree.window.handle
    login_tree.user32.IsIconic.side_effect = [True, False]
    login_tree.window.set_focus = Mock(side_effect=[RuntimeError("focus denied"), None])

    def try_set_foreground(handle):
        if login_tree.user32.SetForegroundWindow.call_count == 2:
            login_tree.foreground = handle

    login_tree.user32.SetForegroundWindow.side_effect = try_set_foreground
    assert WinUIALoginDriver().fill_credentials(TARGET, PASSWORD, keep_logged_in=False)
    login_tree.user32.ShowWindow.assert_called_once_with(hwnd, 9)
    assert login_tree.window.set_focus.call_count == 2
    assert login_tree.user32.SetForegroundWindow.call_count == 2


def test_refocuses_password_step_if_battlenet_recreates_window(login_tree):
    old_window = login_tree.window
    new_window = FakeLoginWindow(login_tree, handle=456)

    def advance():
        login_tree.password_step(TARGET)
        login_tree.windows = [new_window]

    login_tree.email_step(on_continue=advance)
    assert WinUIALoginDriver().fill_credentials(TARGET, PASSWORD)
    assert login_tree.focus_attempts == [old_window.handle, new_window.handle]


def test_inspect_excludes_own_process_and_other_ineligible_windows(login_tree):
    login_tree.email_step()
    own_pid = auto_login.os.getpid()
    valid = login_tree.window
    excluded = [
        FakeLoginWindow(login_tree, pid=own_pid, title="Battle.net 계정 전환기"),
        FakeLoginWindow(login_tree, pid=43, title="Battle.net 로그인"),
        FakeLoginWindow(login_tree, pid=44, title="Battle.net 로그인"),
        FakeLoginWindow(login_tree, pid=valid.pid, visible=False),
        FakeLoginWindow(login_tree, pid=valid.pid, size=(149, 600)),
        FakeLoginWindow(login_tree, pid=valid.pid, size=(400, 149)),
    ]
    login_tree.processes.extend([
        SimpleNamespace(pid=own_pid, info={"name": "Battle.net.exe"}),
        SimpleNamespace(pid=43, info={"name": "unrelated.exe"}),
        SimpleNamespace(pid=44, info={"name": "Agent.exe"}),
    ])
    login_tree.windows = [*excluded, valid]
    driver = WinUIALoginDriver()
    assert driver.inspect().kind == WindowKind.LOGIN
    assert driver.window is valid
    assert all(window.scans == 0 for window in excluded)

    login_tree.windows = excluded
    assert driver.inspect().kind == WindowKind.NONE
    assert driver.window is None


def test_inspect_uses_login_and_verification_over_main_window(login_tree):
    login_tree.email_step()
    main = FakeLoginWindow(SimpleNamespace(controls=[login_tree.control("Edit", "게임 검색")]), handle=456)
    verification = FakeLoginWindow(SimpleNamespace(controls=[login_tree.control("Text", "인증기 승인")]),
                                   title="보안 확인", handle=789)
    login_tree.windows = [main, login_tree.window]
    driver = WinUIALoginDriver()
    assert driver.inspect().kind == WindowKind.LOGIN
    assert driver.window is login_tree.window
    login_tree.windows.append(verification)
    assert driver.inspect().kind == WindowKind.VERIFICATION_REQUIRED
    assert driver.window is verification


def test_inspect_prefers_ready_login_over_previously_seen_incomplete_window(login_tree):
    tree = login_tree
    tree.controls = [tree.control("Text", EMAIL_HEADING)]
    driver = WinUIALoginDriver()
    state = driver.inspect()
    assert state.kind == WindowKind.LOGIN and not state.login_ready
    assert driver.window is tree.window

    ready = FakeLoginWindow(SimpleNamespace(controls=[tree.control("Edit", "이메일")]), handle=456)
    tree.windows.append(ready)
    assert driver.inspect().login_ready
    assert driver.window is ready


@pytest.mark.parametrize("force_relogin", [False, True])
def test_switch_waits_through_loading_before_filling_and_before_reporting_success(
    login_tree, tmp_path, monkeypatch, force_relogin,
):
    tree = login_tree
    svc, account, store, sessions, _, launched = service(
        tmp_path, monkeypatch, [WindowState(WindowKind.NONE)], has=True,
    )
    svc.cancel()
    svc.driver = WinUIALoginDriver()
    monkeypatch.setattr(svc.cancel_event, "wait", lambda _delay: False)
    tree.password_step(account.email)
    password_controls = tree.controls
    submitted = []

    def submit():
        assert tree.password_edit.value == PASSWORD
        assert not store.logged
        submitted.append(True)

    password_controls[-1].on_click = submit
    blank = FakeLoginWindow(SimpleNamespace(controls=[]), size=(400, 650))
    shell = FakeLoginWindow(SimpleNamespace(controls=[tree.control("Text", WELCOME_HEADING)]), size=(400, 650))
    disabled = FakeLoginWindow(SimpleNamespace(controls=[
        tree.control("Text", WELCOME_HEADING),
        tree.control("Edit", "비밀번호", password=True, enabled=False),
        tree.control("Button", "로그인", enabled=False),
    ]), size=(400, 650))
    password_without_submit = FakeLoginWindow(SimpleNamespace(controls=password_controls[:-1]), size=(400, 650))
    spinner = FakeLoginWindow(SimpleNamespace(controls=[tree.control("Text", "로그인 중…")]), size=(1000, 700))
    main = FakeLoginWindow(SimpleNamespace(controls=[tree.control("Button", "게임")]), size=(1100, 700))
    before_submit = deque([blank, shell, disabled, password_without_submit, blank, password_without_submit])
    if force_relogin:
        before_submit.appendleft(main)
    after_submit = deque([blank, spinner, main])

    def windows():
        assert launched == [tmp_path / "Battle.net.exe"]
        assert not store.logged
        if submitted:
            return [after_submit.popleft()]
        assert not tree.events
        return [before_submit.popleft() if before_submit else tree.window]

    monkeypatch.setattr(auto_login, "_uia_windows", windows)
    assert svc.switch_account(account, force_relogin=force_relogin, timeout=1) == (True, "로그인 완료!")
    assert submitted == [True]
    assert not before_submit and not after_submit
    assert store.logged == [account.id]
    assert store.settings.last_active_account_id == account.id
    assert sessions.restored == ([] if force_relogin else [account.id])
    assert sessions.cleared == int(force_relogin)
    assert sessions.edits == [(account.email, not force_relogin)]


@pytest.mark.parametrize(("text", "expected"), [
    ("HeroTag #12345", "HeroTag#12345"),
    ("홍길동 #12345", "홍길동#12345"),
    ("현재 BattleTag:  Player#1234567\n복사", "Player#1234567"),
    ("BattleTag 변경", None),
    ("Player#123", None),
    ("Player#12345678", None),
    (f"{'a' * 33}#1234", None),
])
def test_parse_battletag(text, expected):
    assert parse_battletag(text) == expected


class FakeCopyClipboard(win_clipboard.WinClipboard):
    def __init__(self, initial):
        self.content = initial
        self.version = 0
        self.reads = []
        self.restored = []

    def opened(self, owner, timeout=1.0, cancel_event=None):
        return nullcontext()

    def available(self, format_id):
        assert format_id == win_clipboard.CF_UNICODETEXT
        return isinstance(self.content, str)

    def read_text(self):
        assert isinstance(self.content, str), "Non-text clipboard contents must not be read as text"
        self.reads.append(self.content)
        return self.content

    def sequence(self):
        return self.version

    def copy(self, text):
        self.content = text
        self.version += 1

    def create_window(self, *_):
        return 456

    def destroy_window(self, owner):
        assert owner == 456

    def clear(self):
        self.copy(None)

    def write_text(self, text):
        self.restored.append(text)
        self.copy(text)


@pytest.fixture
def battletag_tree(login_tree, monkeypatch):
    tree = login_tree
    tree.window.origin = (-400, 50)
    tree.window.size = (1000, 780)
    tree.controls = [
        tree.control("Edit", "게임 검색", bounds=(0, 70, 50, 20)),
        tree.control("Text", "Friend #56789", bounds=(0, 420, 50, 20)),
    ]
    tree.user32.GetDpiForWindow = Mock(side_effect=lambda hwnd: 144 if hwnd == tree.window.handle else 192)
    tree.hit_pid = tree.window.pid
    tree.point_handle = 321
    tree.owned_handles = set()
    tree.user32.WindowFromPoint = Mock(return_value=tree.point_handle)

    def point_pid(hwnd, pid_pointer):
        owners = {window.handle: window.pid for window in tree.windows}
        owners.update(dict.fromkeys(tree.owned_handles, tree.window.pid))
        pid_pointer._obj.value = tree.hit_pid if hwnd == tree.point_handle else owners.get(hwnd, 12345)
        return 1

    tree.user32.GetWindowThreadProcessId = Mock(side_effect=point_pid)
    monkeypatch.setattr(win_input, "click_screen", Mock())
    return tree


@pytest.fixture
def battletag_clock(login_tree, monkeypatch):
    clock = SimpleNamespace(now=0.0)

    def sleep(delay):
        clock.now += delay

    clock.monotonic = lambda: clock.now
    clock.sleep = sleep
    monkeypatch.setattr(auto_login, "time", clock)
    monkeypatch.setattr(win_clipboard, "time", clock)
    return clock


def test_extract_battletag_reads_new_uia_popup_text_without_accessing_clipboard(battletag_tree, monkeypatch):
    tree = battletag_tree
    popup = FakeLoginWindow(SimpleNamespace(controls=[tree.control("Text", "홍길동 #12345", bounds=(320, 200, 90, 20))]),
                            handle=789, title="", origin=(280, 149), size=(265, 144))

    def open_popup():
        tree.windows.append(popup)
        tree.foreground = popup.handle

    tree.controls.insert(0, tree.control("Button", "Online", bounds=(-300, 100, 110, 34)))
    tree.controls.append(tree.control("Button", "오프라인으로 표시", bounds=(345, 95, 95, 34), on_click=open_popup))
    clipboard = Mock(side_effect=AssertionError("Layer 1 should not open the clipboard"))
    monkeypatch.setattr(auto_login, "WinClipboard", clipboard)
    assert WinUIALoginDriver().extract_battletag() == "홍길동#12345"
    assert tree.events == [("click", "오프라인으로 표시"), ("escape", popup.handle)]
    clipboard.assert_not_called()
    win_input.click_screen.assert_not_called()


@pytest.mark.parametrize("previous", ["original clipboard text", b"screenshot bitmap"])
def test_extract_battletag_uses_uia_copy_and_handles_text_and_non_text_clipboards(battletag_tree, monkeypatch, previous):
    tree = battletag_tree
    clipboard = FakeCopyClipboard(previous)
    monkeypatch.setattr(auto_login, "WinClipboard", lambda: clipboard)
    decoy = tree.control("Button", "BattleTag 변경", help_text="Copy / Change", on_click=Mock())
    copy = tree.control("Button", "⧉", help_text="배틀태그 복사", bounds=(490, 165, 30, 20),
                        on_click=lambda: clipboard.copy(" HeroTag #12345 "))

    def open_menu():
        tree.controls.extend((decoy, copy))

    tree.controls.append(tree.control("Button", "계정", automation_id="header.profile",
                                      bounds=(310, 90, 125, 25), on_click=open_menu))
    assert WinUIALoginDriver().extract_battletag() == "HeroTag#12345"
    assert tree.events == [("click", "계정"), ("click", "⧉"), ("escape", tree.window.handle)]
    assert clipboard.restored == ([previous] if isinstance(previous, str) else [])
    assert clipboard.reads == ([previous, " HeroTag #12345 "] if isinstance(previous, str) else [" HeroTag #12345 "])
    decoy.on_click.assert_not_called()
    win_input.click_screen.assert_not_called()


@pytest.mark.parametrize("separate_popup", [True, False])
def test_extract_battletag_uses_dpi_scaled_coordinates_as_last_fallback(battletag_tree, monkeypatch, separate_popup):
    tree = battletag_tree
    clipboard = FakeCopyClipboard("old text")
    monkeypatch.setattr(auto_login, "WinClipboard", lambda: clipboard)
    popup = FakeLoginWindow(SimpleNamespace(controls=[]), handle=456, title="", origin=(250, 145), size=(280, 220))
    profile = (600 - 210, 50 + 72)
    expected_copy = (530 - 64, 145 + 56) if separate_popup else (600 - 102, 50 + 157)

    def click(x, y):
        if (x, y) == profile:
            if separate_popup:
                tree.windows.append(popup)
                tree.foreground = popup.handle
        else:
            assert (x, y) == expected_copy
            clipboard.copy("FromClick#1234")

    win_input.click_screen.side_effect = click
    assert WinUIALoginDriver().extract_battletag() == "FromClick#1234"
    assert [call.args for call in win_input.click_screen.call_args_list] == [profile, expected_copy]
    assert tree.events == [("escape", popup.handle if separate_popup else tree.window.handle)]


def test_extract_battletag_does_not_click_coordinates_owned_by_other_process(battletag_tree):
    battletag_tree.hit_pid = 12345
    assert WinUIALoginDriver().extract_battletag() is None
    win_input.click_screen.assert_not_called()


def test_extract_battletag_closes_popup_if_cancelled_during_menu_settle(battletag_tree, monkeypatch):
    tree = battletag_tree
    cancel = threading.Event()
    popup = FakeLoginWindow(SimpleNamespace(controls=[]), handle=789, title="", origin=(280, 149), size=(265, 144))

    def open_popup():
        tree.windows.append(popup)
        tree.foreground = popup.handle
        cancel.set()

    tree.controls.append(tree.control("Button", "Busy", bounds=(345, 95, 95, 34), on_click=open_popup))
    monkeypatch.setattr(WinUIALoginDriver, "_wait", staticmethod(lambda _delay, event: not event.is_set()))
    assert WinUIALoginDriver().extract_battletag(cancel_event=cancel) is None
    assert tree.events == [("click", "Busy"), ("escape", popup.handle)]


@pytest.mark.parametrize("blocked_attempts", [1, 2])
def test_extract_battletag_reopens_profile_when_copy_leaves_stale_clipboard(
    battletag_tree, battletag_clock, monkeypatch, blocked_attempts,
):
    tree = battletag_tree
    clipboard = FakeCopyClipboard("Previous#12345")
    monkeypatch.setattr(auto_login, "WinClipboard", lambda: clipboard)
    attempts = []

    def copy_tag():
        if len(attempts) > blocked_attempts:
            clipboard.copy("Current#54321")

    copy = tree.control("Button", "배틀태그 복사", bounds=(490, 165, 30, 20), on_click=copy_tag)

    def open_menu():
        attempts.append(True)
        tree.controls.append(copy)

    def escape(vk):
        tree.press_key(vk)
        tree.controls.remove(copy)

    tree.controls.append(tree.control("Button", "Online", bounds=(345, 95, 95, 34), on_click=open_menu))
    monkeypatch.setattr(win_input, "press_key", escape)

    assert WinUIALoginDriver().extract_battletag() == "Current#54321"
    assert tree.events == [("click", "Online"), ("click", "배틀태그 복사"),
                           ("escape", tree.window.handle)] * (blocked_attempts + 1)
    assert win_input.click_screen.call_count == blocked_attempts
    assert clipboard.restored == ["Previous#12345"]


def test_extract_battletag_dismisses_separate_promo_and_refocuses_main_window(
    battletag_tree, battletag_clock, monkeypatch,
):
    tree = battletag_tree
    clipboard = FakeCopyClipboard("Previous#12345")
    monkeypatch.setattr(auto_login, "WinClipboard", lambda: clipboard)

    def dismiss():
        tree.windows.remove(promo)
        tree.foreground = 0

    promo = FakeLoginWindow(
        SimpleNamespace(controls=[tree.control("Button", "닫기", bounds=(210, 240, 30, 25), on_click=dismiss)]),
        handle=456, title="Battle.net 소식", origin=(-280, 180), size=(600, 440),
    )
    copy = tree.control("Button", "배틀태그 복사", bounds=(490, 165, 30, 20),
                        on_click=lambda: clipboard.copy("Current#54321"))
    attempts = 0

    def open_menu():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            tree.windows.append(promo)
            tree.foreground = promo.handle
        else:
            tree.controls.append(copy)

    tree.controls.append(tree.control("Button", "Online", bounds=(345, 95, 95, 34), on_click=open_menu))

    assert WinUIALoginDriver().extract_battletag() == "Current#54321"
    assert tree.events == [
        ("click", "Online"), ("escape", promo.handle), ("click", "닫기"),
        ("click", "Online"), ("click", "배틀태그 복사"), ("escape", tree.window.handle),
    ]
    assert tree.focus_attempts == [tree.window.handle, tree.window.handle]


def test_extract_battletag_cancellation_during_retry_skips_next_profile_click(
    battletag_tree, battletag_clock, monkeypatch,
):
    tree = battletag_tree
    clipboard = FakeCopyClipboard("Previous#12345")
    monkeypatch.setattr(auto_login, "WinClipboard", lambda: clipboard)
    tree.controls.append(tree.control("Button", "Online", bounds=(345, 95, 95, 34)))
    stopped = threading.Event()
    cancel = Mock(wraps=stopped)

    def wait(delay):
        if delay == 0.45:
            stopped.set()
        else:
            battletag_clock.sleep(delay)
        return stopped.is_set()

    cancel.wait.side_effect = wait

    assert WinUIALoginDriver().extract_battletag(cancel_event=cancel) is None
    assert stopped.is_set()
    assert tree.events == [("click", "Online"), ("escape", tree.window.handle)]
    assert clipboard.content == "Previous#12345"
    assert battletag_clock.now < 2


@pytest.mark.parametrize("timeout", [0.2, 12.0])
def test_extract_battletag_respects_deadline_and_attempt_limit(
    battletag_tree, battletag_clock, monkeypatch, timeout,
):
    tree = battletag_tree
    clipboard = FakeCopyClipboard("Previous#12345")
    monkeypatch.setattr(auto_login, "WinClipboard", lambda: clipboard)
    tree.controls.append(tree.control("Button", "Online", bounds=(345, 95, 95, 34)))

    assert WinUIALoginDriver().extract_battletag(timeout=timeout) is None
    assert tree.events == [("click", "Online"), ("escape", tree.window.handle)] * 5
    assert battletag_clock.now <= 5 * timeout + 4 * min(0.45, timeout)


def test_copy_accepts_owned_foreground_hwnd_missing_from_uia_windows(
    battletag_tree, battletag_clock, monkeypatch, caplog,
):
    tree = battletag_tree
    owned_popup = 789
    tree.owned_handles.add(owned_popup)
    clipboard = FakeCopyClipboard("Previous#12345")
    monkeypatch.setattr(auto_login, "WinClipboard", lambda: clipboard)
    caplog.set_level("INFO", logger="bnet_switcher.battletag")
    copy = tree.control("Button", "배틀태그 복사", bounds=(490, 165, 30, 20),
                        on_click=lambda: clipboard.copy("Current#54321"))

    def open_menu():
        tree.controls.append(copy)
        tree.foreground = owned_popup

    tree.controls.append(tree.control("Button", "Online", bounds=(345, 95, 95, 34), on_click=open_menu))
    assert WinUIALoginDriver().extract_battletag() == "Current#54321"
    assert tree.events == [("click", "Online"), ("click", "배틀태그 복사"), ("escape", owned_popup)]
    assert "dropdown_hwnd=none foreground_hwnd=789 foreground_owned=True" in caplog.text
    assert "layer=2 result=valid_fresh_tag" in caplog.text
    assert "sequence_changed=True" in caplog.text
    assert "Previous#12345" not in caplog.text and "Current#54321" not in caplog.text


def test_copy_does_not_click_after_foreign_window_takes_focus(
    battletag_tree, battletag_clock, monkeypatch, caplog,
):
    tree = battletag_tree
    clipboard = Mock()
    monkeypatch.setattr(auto_login, "WinClipboard", clipboard)
    caplog.set_level("INFO", logger="bnet_switcher.battletag")
    copy = tree.control("Button", "배틀태그 복사", bounds=(490, 165, 30, 20), on_click=Mock())

    def open_menu():
        tree.controls.append(copy)
        tree.foreground = 999

    tree.controls.append(tree.control("Button", "Online", bounds=(345, 95, 95, 34), on_click=open_menu))
    assert WinUIALoginDriver().extract_battletag() is None
    assert tree.events == [("click", "Online")] * 5
    copy.on_click.assert_not_called()
    clipboard.assert_not_called()
    assert "result=foreground_not_battlenet" in caplog.text


def test_layer_one_ignores_a_new_friend_tag_outside_profile_region(battletag_tree, monkeypatch):
    tree = battletag_tree
    clipboard = FakeCopyClipboard("Previous#12345")
    monkeypatch.setattr(auto_login, "WinClipboard", lambda: clipboard)
    copy = tree.control("Button", "배틀태그 복사", bounds=(490, 165, 30, 20),
                        on_click=lambda: clipboard.copy("Current#54321"))

    def open_menu():
        tree.controls.extend((tree.control("Text", "Friend#98765", bounds=(320, 420, 90, 20)), copy))

    tree.controls.append(tree.control("Button", "Online", bounds=(345, 95, 95, 34), on_click=open_menu))
    assert WinUIALoginDriver().extract_battletag() == "Current#54321"
    assert ("click", "배틀태그 복사") in tree.events


def test_slow_first_scan_gets_a_new_attempt_budget_without_full_tree_scans(
    battletag_tree, battletag_clock, monkeypatch, caplog,
):
    tree = battletag_tree
    no_full_scan = Mock(side_effect=AssertionError("Extraction must avoid full UIA walks"))
    monkeypatch.setattr(tree.window, "descendants", no_full_scan)
    clipboard = FakeCopyClipboard("Previous#12345")
    monkeypatch.setattr(auto_login, "WinClipboard", lambda: clipboard)
    caplog.set_level("INFO", logger="bnet_switcher.battletag")
    children_calls = 0

    def slow_once():
        nonlocal children_calls
        children_calls += 1
        if children_calls == 2:
            battletag_clock.sleep(13.0)
        return tree.controls

    monkeypatch.setattr(tree.window, "children", slow_once)
    copy = tree.control("Button", "배틀태그 복사", bounds=(490, 165, 30, 20),
                        on_click=lambda: clipboard.copy("Current#54321"))
    tree.controls.append(tree.control("Button", "Online", bounds=(345, 95, 95, 34),
                                      on_click=lambda: tree.controls.append(copy)))
    assert WinUIALoginDriver().extract_battletag() == "Current#54321"
    assert "attempt=1 result=attempt_timeout" in caplog.text
    assert "attempt=2 result=captured" in caplog.text
    no_full_scan.assert_not_called()


@pytest.fixture
def battletag_batch(tmp_path, monkeypatch):
    store = AccountStore(tmp_path / "store")
    password = store.add_account(Account.create("player", "player@example.com", encrypted_password="encrypted"))
    snapshot = store.add_account(Account.create(
        "Custom alias", "known@example.com", encrypted_password="encrypted", battletag="Old#1234",
    ))
    unavailable = store.add_account(Account.create("Unavailable", "none@example.com", has_session=True))
    sessions = FakeSessions()
    sessions.has_snapshot = lambda account_id: account_id in (snapshot.id, unavailable.id)
    driver = Mock()
    driver.inspect.return_value = WindowState(WindowKind.MAIN_APP)
    driver.extract_battletag.side_effect = lambda **_: (
        "홍길동#12345" if sessions.edits[-1][0] == password.email else "Refreshed#5678"
    )
    closer = Mock(return_value=True)
    statuses = []
    switcher = AutoLoginService(store, sessions, driver, process_closer=closer,
                                launcher=Mock(), status_callback=statuses.append)
    monkeypatch.setattr(auto_login, "detect_install_dir", lambda _override: tmp_path)
    return SimpleNamespace(service=switcher, store=store, password=password, snapshot=snapshot,
                           unavailable=unavailable, sessions=sessions, statuses=statuses, closer=closer)


@pytest.mark.parametrize(("mode", "save_session", "expected_count"), [
    ("unregistered", False, 1),
    ("all", True, 2),
    ("all", False, 2),
])
def test_extract_battletags_batch_filters_persists_and_optionally_saves_sessions(
    battletag_batch, mode, save_session, expected_count,
):
    batch = battletag_batch
    progress = []

    def on_progress(item):
        saved = AccountStore(batch.store.root).get_account(item.account_id)
        assert saved.battletag == item.battletag
        assert saved.nickname == ("홍길동#12345" if saved.id == batch.password.id else "Custom alias")
        progress.append(item)

    ok, summary, result = batch.service.extract_battletags_batch(
        mode, save_session, fill_empty_nickname=True, progress_callback=on_progress,
    )
    intended = [batch.password, batch.snapshot][:expected_count]
    assert ok and not result.cancelled
    assert result.extracted_count == expected_count
    assert result.failed_count == result.skipped_count == result.verification_count == 0
    assert f"성공 {expected_count}개" in summary
    assert [item.account_id for item in progress] == [account.id for account in intended]
    assert batch.sessions.saved == ([(account.id, account.email) for account in intended] if save_session else [])
    assert all(batch.store.get_account(account.id).has_session is save_session for account in intended)
    assert batch.closer.call_count == (2 if save_session else 1) * expected_count
    assert batch.store.get_account(batch.snapshot.id).battletag == ("Old#1234" if mode == "unregistered" else "Refreshed#5678")
    assert batch.store.get_account(batch.unavailable.id).battletag == ""
    assert all(status.startswith("[") for status in batch.statuses)
    assert f"[1/{expected_count}] {batch.password.email} 로그인 중…" in batch.statuses
    assert f"[1/{expected_count}] {batch.password.email} 배틀태그 추출 중…" in batch.statuses


@pytest.mark.parametrize(("mode", "excluded_count"), [("unregistered", 1), ("all", 2)])
def test_batch_skips_excluded_accounts_and_passwordless_snapshots(battletag_batch, monkeypatch, mode, excluded_count):
    batch = battletag_batch
    batch.store.set_excluded(batch.snapshot.id, True)
    excluded = batch.store.add_account(Account.create(
        "Excluded", "excluded@example.com", encrypted_password="encrypted", excluded=True,
    ))
    switch = Mock(wraps=batch.service.switch_account)
    monkeypatch.setattr(batch.service, "switch_account", switch)

    ok, summary, result = batch.service.extract_battletags_batch(mode, save_session=False)

    assert ok and not result.cancelled
    assert result.excluded_count == excluded_count
    assert f"제외 {excluded_count}개" in summary
    assert [item.account_id for item in result.items] == [batch.password.id]
    assert result.extracted_count == 1 and result.skipped_count == 0
    assert switch.call_count == 1 and switch.call_args.args == (batch.password,)
    assert batch.sessions.edits == [(batch.password.email, True)]
    assert batch.store.get_account(excluded.id).battletag == ""
    assert batch.store.get_account(batch.snapshot.id).battletag == "Old#1234"
    assert batch.store.get_account(batch.unavailable.id).battletag == ""


def test_extract_battletags_batch_continues_after_verification_and_login_failure(battletag_batch):
    batch = battletag_batch
    failed = batch.unavailable
    failed.encrypted_password = "encrypted"
    batch.store.update_account(failed)
    batch.service.driver.inspect.side_effect = [
        WindowState(WindowKind.VERIFICATION_REQUIRED, "Continue on your device"),
        WindowState(WindowKind.MAIN_APP),
        WindowState(WindowKind.NONE),
    ]
    ok, _, result = batch.service.extract_battletags_batch("all", timeout=0)
    assert ok and not result.cancelled
    assert [item.status for item in result.items] == ["verification_required", "extracted", "failed"]
    assert result.verification_count == result.extracted_count == result.failed_count == 1
    assert any(f"{batch.password.email} Continue on your device" in status for status in batch.statuses)
    assert batch.store.get_account(batch.password.id).battletag == ""
    assert batch.sessions.saved == [(batch.snapshot.id, batch.snapshot.email)]


def test_batch_reports_failed_capture_before_continuing_without_saving_stale_tag(battletag_batch, caplog):
    batch = battletag_batch
    batch.service.driver.extract_battletag.side_effect = [None, "Fresh#12345"]
    caplog.set_level("INFO", logger="bnet_switcher.battletag")
    ok, summary, result = batch.service.extract_battletags_batch("all", save_session=False)
    assert ok and [item.status for item in result.items] == ["failed", "extracted"]
    assert result.items[0].battletag == ""
    assert batch.store.get_account(batch.password.id).battletag == ""
    assert batch.store.get_account(batch.snapshot.id).battletag == "Fresh#12345"
    assert "실패 1개" in summary
    assert "batch_item=1/2 extraction_result=failed batch_continues=True" in caplog.text
    assert "batch_item=2/2 extraction_result=saved" in caplog.text
    assert batch.password.email not in caplog.text and "Fresh#12345" not in caplog.text


def test_battletag_diagnostics_write_to_app_log(tmp_path, monkeypatch):
    import logging
    from bnet_switcher.main import configure_battletag_logging

    logger = logging.getLogger("bnet_switcher.battletag")
    monkeypatch.setattr(logger, "handlers", [])
    monkeypatch.setattr(logger, "propagate", True)
    monkeypatch.setattr(logger, "level", logger.level)
    configure_battletag_logging(tmp_path)
    try:
        logger.info("attempt=1 result=attempt_timeout")
        assert "INFO attempt=1 result=attempt_timeout" in (tmp_path / "app.log").read_text(encoding="utf-8")
    finally:
        for handler in logger.handlers:
            handler.close()


def test_battletag_batch_waits_for_confirmed_login_before_extraction_or_session_save(battletag_batch, monkeypatch):
    batch = battletag_batch
    monkeypatch.setattr(batch.store, "get_password", lambda _account: PASSWORD)
    monkeypatch.setattr(batch.service.cancel_event, "wait", lambda _delay: False)
    blank = classify_window("Battle.net", [], [], (400, 650))
    shell = classify_window("Battle.net", [EMAIL_HEADING], [], (400, 650))
    form = classify_window("Battle.net", [EMAIL_HEADING], [{"type": "Edit", "name": "이메일"}], (400, 650))
    main = classify_window("Battle.net", ["게임", "플레이"], [], (1000, 600))
    frames = deque([
        (1, blank), (1, shell), (1, form), (1, blank), (1, main),
        (2, blank), (2, main),
    ])

    def inspect():
        account_number, state = frames.popleft()
        assert batch.service.launcher.call_count == account_number
        assert batch.closer.call_count == 2 * account_number - 1
        assert len(batch.sessions.saved) == account_number - 1
        assert batch.service.driver.extract_battletag.call_count == account_number - 1
        return state

    batch.service.driver.inspect.side_effect = inspect
    batch.service.driver.fill_credentials.return_value = True
    ok, _, result = batch.service.extract_battletags_batch("all", timeout=1)
    assert ok and result.extracted_count == 2
    assert not frames
    batch.service.driver.fill_credentials.assert_called_once_with(
        batch.password.email, PASSWORD, True, batch.service.cancel_event,
    )
    assert batch.sessions.saved == [(a.id, a.email) for a in (batch.password, batch.snapshot)]
    assert batch.closer.call_count == 4


def test_extract_battletags_batch_cancel_keeps_completed_tags_and_skips_remaining(battletag_batch):
    batch = battletag_batch
    ok, summary, result = batch.service.extract_battletags_batch(
        "all", progress_callback=lambda _item: batch.service.cancel(),
    )
    assert ok and result.cancelled and "취소" in summary
    assert [item.status for item in result.items] == ["extracted", "skipped"]
    assert result.extracted_count == result.skipped_count == 1
    assert batch.store.get_account(batch.password.id).battletag == "홍길동#12345"
    assert batch.store.get_account(batch.snapshot.id).battletag == "Old#1234"
    assert batch.sessions.saved == []
    assert batch.service.launcher.call_count == 1


def test_extract_battletags_batch_does_not_clear_cancellation_at_switch_boundary(battletag_batch):
    batch = battletag_batch
    batch.service.status = lambda message: batch.service.cancel() if "로그인 중" in message else None
    ok, _, result = batch.service.extract_battletags_batch("all")
    assert ok and result.cancelled and result.skipped_count == 2
    assert batch.service.cancel_event.is_set()
    batch.closer.assert_not_called()
    batch.service.launcher.assert_not_called()


def test_extract_battletag_from_open_window_saves_without_switching(battletag_batch):
    batch = battletag_batch
    batch.service.driver.extract_battletag.side_effect = None
    batch.service.driver.extract_battletag.return_value = "Open#6789"
    ok, message = batch.service.extract_battletag_from_open_window(batch.unavailable)
    assert ok and "Open#6789" in message
    assert batch.store.get_account(batch.unavailable.id).battletag == "Open#6789"
    batch.service.launcher.assert_not_called()
    batch.closer.assert_not_called()
