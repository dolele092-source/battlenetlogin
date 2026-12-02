from dataclasses import dataclass, replace
from enum import Enum, auto
from collections import deque
from contextlib import suppress
import ctypes
from ctypes import wintypes
import logging
import os
import re
import threading
import time
import subprocess

import psutil

from .bnet_paths import detect_install_dir
from . import process_manager, win_input
from .win_clipboard import WinClipboard


_battletag_log = logging.getLogger("bnet_switcher.battletag")


class _BattleTagAttemptFailed(RuntimeError):
    pass


class WindowKind(Enum):
    NONE = auto()
    LOGIN = auto()
    MAIN_APP = auto()
    VERIFICATION_REQUIRED = auto()


@dataclass
class WindowState:
    kind: WindowKind
    detail: str = ""
    login_ready: bool = True


class LoginScreen(str, Enum):
    EMAIL = "email_step"
    PASSWORD = "password_step"
    COMBINED = "combined"
    VERIFICATION = "verification"
    UNKNOWN = "unknown"


VERIFICATION_CUES = (
    "인증기", "승인", "보안 코드", "보안 확인", "2단계 인증", "캡차", "로봇",
    "authenticator", "approve", "verification", "security code", "two-factor", "captcha", "human", "2fa",
)
VERIFICATION_MESSAGE = "인증기 승인 또는 보안 확인을 직접 완료해 주세요."
EXCLUDED_ACCOUNT_MESSAGE = "제외로 설정된 계정입니다. 제외 체크를 해제한 뒤 다시 시도해 주세요."
SWITCH_ACCOUNT_LABELS = ("계정 전환", "switch account", "change account", "not you", "다른 계정")
WELCOME_CUES = ("돌아오신 걸 환영합니다", "welcome back", "계정 전환", "switch account")
LOGIN_CUES = ("로그인 또는 회원 가입", "패스키 사용", "log in or create an account", "use passkey", *WELCOME_CUES)
EMAIL_HINTS = ("이메일", "휴대전화", "email", "phone", "account")
PASSWORD_HINTS = ("비밀번호", "암호", "password")
SEARCH_HINTS = ("게임 검색", "search games")
CONTINUE_LABELS = ("계속", "continue", "다음", "next")
LOGIN_LABELS = ("로그인", "log in", "sign in")
LOGIN_ACTION_TYPES = ("Button", "Hyperlink")
KEEP_LOGGED_IN_LABELS = ("로그인 상태 유지하기", "로그인 상태 유지", "keep me logged in")
EMAIL_ADDRESS = re.compile(r"[\w.!#$%&'*+/=?^`{|}~+-]+@[\w-]+(?:\.[\w-]+)*")
BATTLETAG_PATTERN = re.compile(r"(?<![^\s#@:/\\])([^\s#@:/\\]{2,32})\s*#(\d{4,7})(?!\d)")
PRESENCE_LABELS = ("오프라인으로 표시", "온라인", "자리 비움", "다른 용무 중", "appear offline", "online", "away", "busy")
MAIN_NAVIGATION_LABELS = (
    "홈", "게임", "샵", "플레이", "게임 검색", "대화 및 그룹", "친구", "즐겨찾기", "지금 플레이",
    "home", "games", "shop", "play", "search games", "friends", "social", "chats and groups", "favorites", "play now",
)


def parse_battletag(text: str) -> str | None:
    match = BATTLETAG_PATTERN.search(text)
    return "#".join(match.groups()) if match else None


def _normalized(text):
    return " ".join((text or "").split()).casefold()


def _has_cue(text, cues):
    return any(cue in text for cue in cues)


def _field_description(info):
    return _normalized(" ".join(info.get(key) or "" for key in ("name", "placeholder", "automation_id")))


def _login_fields(text, controls_info):
    edits = {}
    for i, info in enumerate(controls_info):
        if info.get("type") == "Edit" and info.get("enabled", True):
            name = _field_description(info)
            if not _has_cue(name, SEARCH_HINTS):
                edits[i] = name
    passwords = [
        i for i, name in edits.items()
        if controls_info[i].get("password") or controls_info[i].get("is_password") or _has_cue(name, PASSWORD_HINTS)
    ]
    if not passwords and len(edits) == 1 and _has_cue(text, WELCOME_CUES):
        passwords = list(edits)
    email = max((i for i in edits if i not in passwords), key=lambda i: _has_cue(edits[i], EMAIL_HINTS), default=None)
    return email, next(iter(passwords), None)


def _screen_for_fields(email, password):
    if password is not None:
        return LoginScreen.PASSWORD if email is None else LoginScreen.COMBINED
    return LoginScreen.UNKNOWN if email is None else LoginScreen.EMAIL


def _visible_text(texts, controls_info):
    if isinstance(texts, str):
        texts = (texts,)
    return _normalized(" ".join((*texts, *(info.get("name") or "" for info in controls_info))))


def _verification_required(text):
    # Displayed account addresses can contain words like "human" or "verification".
    return _has_cue(EMAIL_ADDRESS.sub("", text), VERIFICATION_CUES)


def detect_login_screen(texts, controls_info):
    text = _visible_text(texts, controls_info)
    if _verification_required(text):
        return LoginScreen.VERIFICATION
    return _screen_for_fields(*_login_fields(text, controls_info))


def select_labeled_control(controls_info, labels, control_types, *, allow_other_types=False, allow_contains=False):
    """Return the index of the best matching UIA descendant."""
    matches = []
    for i, info in enumerate(controls_info):
        control_type = info.get("type")
        if control_type not in control_types and not allow_other_types:
            continue
        priority = control_types.index(control_type) if control_type in control_types else len(control_types)
        for value in (info.get("name"), info.get("text")):
            caption = _normalized(value)
            if caption in labels:
                matches.append((0, priority, len(caption), i))
            elif caption.rstrip(". …:!?？！：") in labels:
                matches.append((1, priority, len(caption), i))
            elif allow_contains and _has_cue(caption, labels):
                matches.append((2, priority, len(caption), i))
    return min(matches)[-1] if matches else None


def _switch_account_index(controls_info):
    index = select_labeled_control(controls_info, SWITCH_ACCOUNT_LABELS, ("Hyperlink", "Button", "Text"),
                                   allow_other_types=True, allow_contains=True)
    return index if index is not None and controls_info[index].get("enabled", True) else None


def classify_window(title, texts, controls_info, size=None):
    title_text = _normalized(title)
    text = f"{title_text} {_visible_text(texts, controls_info)}"
    if _verification_required(text):
        return WindowState(WindowKind.VERIFICATION_REQUIRED, VERIFICATION_MESSAGE)

    email, password = _login_fields(text, controls_info)
    switch = _switch_account_index(controls_info)
    submit = select_labeled_control(controls_info, LOGIN_LABELS, LOGIN_ACTION_TYPES)
    email_step = email is not None and (
        _has_cue(_field_description(controls_info[email]), EMAIL_HINTS)
        or select_labeled_control(controls_info, CONTINUE_LABELS, LOGIN_ACTION_TYPES) is not None
    )
    if (_has_cue(title_text, ("로그인", "login", "sign in", "log in")) or _has_cue(text, LOGIN_CUES)
            or password is not None or email_step or switch is not None or submit is not None):
        return WindowState(WindowKind.LOGIN, login_ready=email is not None or password is not None or switch is not None)

    if isinstance(texts, str):
        texts = texts.splitlines()
    labels = {_normalized(value).rstrip(". …:!?？！：") for value in texts}
    labels.update(
        _normalized(info.get(key)).rstrip(". …:!?？！：")
        for info in controls_info for key in ("name", "text")
    )
    search = any(
        info.get("type") == "Edit" and _has_cue(_field_description(info), SEARCH_HINTS)
        for info in controls_info
    )
    full_size = size is None or (size[0] >= 750 and size[1] >= 520)
    if search or labels.intersection(MAIN_NAVIGATION_LABELS) or (full_size and labels.intersection(PRESENCE_LABELS)):
        return WindowState(WindowKind.MAIN_APP)
    return WindowState(WindowKind.NONE)


def _battle_net_pids():
    return {
        process.pid for process in psutil.process_iter(["name"])
        if (process.info.get("name") or "").casefold() == "battle.net.exe"
    }


def _uia_windows():
    from pywinauto import Desktop

    return Desktop(backend="uia").windows()


def _battle_net_windows(windows, bnet_pids, min_size=150):
    own_pid = os.getpid()
    for window in windows:
        try:
            pid = window.process_id()
            if pid == own_pid or pid not in bnet_pids or not window.handle or not window.is_visible():
                continue
            rect = window.rectangle()
            if rect.width() >= min_size and rect.height() >= min_size:
                yield window
        except Exception:
            # UIA windows can disappear during enumeration.
            continue


@dataclass
class _WindowSnapshot:
    window: object
    state: WindowState
    texts: list[str]
    controls: list
    info: list[dict]

    def select(self, labels, control_types, **options):
        index = select_labeled_control(self.info, labels, control_types, **options)
        return self.controls[index] if index is not None else None

    def login_fields(self):
        indices = _login_fields(_visible_text(self.texts, self.info), self.info)
        return tuple(self.controls[i] if i is not None else None for i in indices)

    def switch_account_control(self):
        index = _switch_account_index(self.info)
        return self.controls[index] if index is not None else None


def _read_window(window, descendants=None):
    title = window.window_text() or ""
    rect = window.rectangle()
    texts, controls, info = [title], [], []
    for control in window.descendants() if descendants is None else descendants:
        try:
            if not control.is_visible():
                continue
            element = control.element_info
            control_type = element.control_type
            name = element.name or ""
            caption = ""
            if control_type != "Edit":
                with suppress(Exception):
                    caption = control.window_text() or ""
            control_info = {"type": control_type, "name": name, "text": caption}
            if control_type == "Edit" or _has_cue(_normalized(f"{name} {caption}"), SWITCH_ACCOUNT_LABELS):
                with suppress(Exception):
                    control_info["enabled"] = control.is_enabled()
            if control_type == "Edit":
                with suppress(Exception):
                    control_info["password"] = bool(
                        getattr(element.element, "CurrentIsPassword", False) or getattr(element, "is_password", False)
                    )
                with suppress(Exception):
                    control_info["placeholder"] = element.element.CurrentHelpText
                with suppress(Exception):
                    control_info["automation_id"] = element.automation_id
            else:
                texts.extend((name, caption))
            controls.append(control)
            info.append(control_info)
        except Exception:
            continue
    state = classify_window(title, texts, info, (rect.width(), rect.height()))
    return _WindowSnapshot(window, state, texts, controls, info)


class LoginWindowDriver:
    def inspect(self):
        raise NotImplementedError

    def fill_credentials(self, email, password, keep_logged_in=True, cancel_event=None):
        raise NotImplementedError

    def extract_battletag(self, timeout=12.0, cancel_event=None) -> str | None:
        raise NotImplementedError


class WinUIALoginDriver(LoginWindowDriver):
    def __init__(self):
        self.window = None
        self._snapshot = None

    @staticmethod
    def _foreground_hwnd():
        foreground = ctypes.windll.user32.GetForegroundWindow
        foreground.argtypes = ()
        foreground.restype = wintypes.HWND
        return foreground()

    def _is_foreground(self, hwnd):
        return self._foreground_hwnd() == hwnd

    @staticmethod
    def _window_pid(hwnd):
        if not hwnd:
            return None
        get_pid = ctypes.windll.user32.GetWindowThreadProcessId
        get_pid.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        get_pid.restype = wintypes.DWORD
        pid = wintypes.DWORD()
        if get_pid(hwnd, ctypes.byref(pid)):
            return pid.value
        return None

    def _is_battlenet_foreground(self, bnet_pids):
        return self._window_pid(self._foreground_hwnd()) in bnet_pids

    def _ensure_foreground(self, hwnd, *, deadline=None, cancel_event=None):
        user32 = ctypes.windll.user32
        user32.IsIconic.argtypes = (wintypes.HWND,)
        user32.IsIconic.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
        user32.ShowWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
        user32.SetForegroundWindow.restype = wintypes.BOOL
        for _ in range(3):
            if self._cancelled(cancel_event) or (deadline is not None and time.monotonic() >= deadline):
                return False
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            if self._is_foreground(hwnd):
                return True
            try:
                self.window.set_focus()
            except Exception:
                pass
            if not self._is_foreground(hwnd):
                user32.SetForegroundWindow(hwnd)
            if self._is_foreground(hwnd):
                return True
            delay = 0.15 if deadline is None else min(0.15, deadline - time.monotonic())
            if delay <= 0 or not self._wait(delay, cancel_event):
                return False
        return self._is_foreground(hwnd)

    def inspect(self):
        previous = self.window
        self.window = self._snapshot = None
        try:
            pids = _battle_net_pids()
            if not pids:
                return WindowState(WindowKind.NONE)
            candidates = _battle_net_windows(_uia_windows(), pids)
            priority = (WindowKind.VERIFICATION_REQUIRED, WindowKind.LOGIN, WindowKind.MAIN_APP)
            best_rank = None
            for window in candidates:
                try:
                    snapshot = _read_window(window)
                    if snapshot.state.kind not in priority:
                        continue
                    rank = (priority.index(snapshot.state.kind), not snapshot.state.login_ready,
                            window.handle != getattr(previous, "handle", None))
                    if best_rank is None or rank < best_rank:
                        self._snapshot, best_rank = snapshot, rank
                except Exception:
                    continue
        except Exception:
            return WindowState(WindowKind.NONE)
        if self._snapshot is None:
            return WindowState(WindowKind.NONE)
        self.window = self._snapshot.window
        return self._snapshot.state

    @staticmethod
    def _cancelled(cancel_event):
        return cancel_event is not None and cancel_event.is_set()

    def _wait_for_screen(self, screens, timeout, cancel_event, *, require_submit=False):
        deadline = time.monotonic() + timeout
        while not self._cancelled(cancel_event):
            state = self.inspect()
            if state.kind == WindowKind.VERIFICATION_REQUIRED:
                return None
            if state.kind == WindowKind.LOGIN and state.login_ready:
                snapshot = self._snapshot
                if (screens is None or detect_login_screen(snapshot.texts, snapshot.info) in screens) and (
                    not require_submit or snapshot.select(LOGIN_LABELS, LOGIN_ACTION_TYPES) is not None
                ):
                    return snapshot
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            delay = min(0.15, remaining)
            if cancel_event is None:
                time.sleep(delay)
            elif cancel_event.wait(delay):
                return None
        return None

    @staticmethod
    def _wait(delay, cancel_event):
        if cancel_event is None:
            time.sleep(delay)
            return True
        return not cancel_event.wait(delay)

    @staticmethod
    def _center_in(rect, region):
        left, top, right, bottom = region
        return (rect.width() > 0 and rect.height() > 0
                and left <= (rect.left + rect.right) / 2 < right
                and top <= (rect.top + rect.bottom) / 2 < bottom)

    def _region_controls(self, window, region, deadline, cancel_event):
        left, top, right, bottom = region
        pending = deque([(window, 0)])
        for _ in range(180):
            if not pending or self._cancelled(cancel_event) or time.monotonic() >= deadline:
                break
            control, depth = pending.popleft()
            with suppress(Exception):
                rect = control.rectangle()
                if rect.width() > 0 and rect.height() > 0 and (
                    rect.right <= left or rect.bottom <= top or rect.left >= right or rect.top >= bottom
                ):
                    continue
                if depth and self._center_in(rect, region):
                    yield control
                if depth < 10:
                    pending.extend((child, depth + 1) for child in control.children())

    def _wait_for_main_window(self, bnet_pids, deadline, cancel_event):
        while not self._cancelled(cancel_event) and time.monotonic() < deadline:
            windows = list(_battle_net_windows(_uia_windows(), bnet_pids))
            cached = self._snapshot
            if cached and cached.state.kind == WindowKind.MAIN_APP:
                for window in windows:
                    if window.handle == cached.window.handle:
                        self.window = window
                        return window
            for window in windows:
                with suppress(Exception):
                    rect = window.rectangle()
                    scale = self._dpi_scale(window.handle)
                    header = (rect.left, rect.top, rect.right, rect.top + int(150 * scale))
                    scan_deadline = min(deadline, time.monotonic() + 0.8)
                    snapshot = _read_window(window, self._region_controls(window, header, scan_deadline, cancel_event))
                    if snapshot.state.kind == WindowKind.MAIN_APP:
                        self.window, self._snapshot = window, snapshot
                        return window
                if self._cancelled(cancel_event) or time.monotonic() >= deadline:
                    break
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._wait(min(0.15, remaining), cancel_event):
                break
        return None

    @staticmethod
    def _dpi_scale(hwnd):
        get_dpi = getattr(ctypes.windll.user32, "GetDpiForWindow", None)
        if get_dpi is None:
            return 1.0
        get_dpi.argtypes = (wintypes.HWND,)
        get_dpi.restype = wintypes.UINT
        return (get_dpi(hwnd) or 96) / 96.0

    @staticmethod
    def _profile_control(snapshot, rect, scale):
        matches = []
        for control, info in zip(snapshot.controls, snapshot.info):
            try:
                cr = control.rectangle()
                if not (0 <= cr.top - rect.top < int(120 * scale) and cr.left > rect.left + rect.width() * 0.55):
                    continue
                label = _normalized(f"{info['name']} {info['text']}")
                automation_id = _normalized(getattr(control.element_info, "automation_id", ""))
                if _has_cue(label, PRESENCE_LABELS) or _has_cue(automation_id, ("profile", "presence")):
                    matches.append((info["type"] not in ("Button", "MenuItem", "SplitButton"), control))
            except Exception:
                continue
        return min(matches, key=lambda match: match[0])[1] if matches else None

    @staticmethod
    def _is_copy_control(control, info):
        element = control.element_info
        automation_id = help_text = ""
        with suppress(Exception):
            automation_id = element.automation_id
        with suppress(Exception):
            help_text = element.element.CurrentHelpText
        label = _normalized(f"{info['name']} {info['text']} {help_text} {automation_id}")
        return _has_cue(label, ("복사", "copy")) and not _has_cue(label, ("변경", "change"))

    @staticmethod
    def _popup_windows(windows, previous_handles, main_rect, scale):
        popups = []
        for window in windows:
            try:
                if window.handle in previous_handles:
                    continue
                rect = window.rectangle()
                if (abs(rect.right - main_rect.right) <= int(300 * scale)
                        and -int(20 * scale) <= rect.top - main_rect.top <= int(150 * scale)
                        and rect.width() >= int(64 * scale) and rect.height() >= int(40 * scale)):
                    popups.append((abs(rect.right - main_rect.right), window))
            except Exception:
                continue
        return [window for _, window in sorted(popups, key=lambda match: match[0])]

    def _require_battlenet_foreground(self, bnet_pids):
        if not self._is_battlenet_foreground(bnet_pids):
            raise _BattleTagAttemptFailed("foreground_not_battlenet")

    def _click_battletag_point(self, x, y, bnet_pids):
        self._require_battlenet_foreground(bnet_pids)
        user32 = ctypes.windll.user32
        user32.WindowFromPoint.argtypes = (wintypes.POINT,)
        user32.WindowFromPoint.restype = wintypes.HWND
        target = user32.WindowFromPoint(wintypes.POINT(x, y))
        if self._window_pid(target) not in bnet_pids:
            raise _BattleTagAttemptFailed("click_target_not_battlenet")
        self._require_battlenet_foreground(bnet_pids)
        win_input.click_screen(x, y)

    def _open_profile_menu(self, main, rect, scale, before, bnet_pids, attempt):
        profile = self._profile_control(before, rect, scale)
        _battletag_log.info("attempt=%d profile_uia_found=%s", attempt, profile is not None)
        if profile is not None:
            try:
                self._click(profile, main.handle, use_log=False)
            except Exception as exc:
                _battletag_log.info("attempt=%d profile_uia_error=%s", attempt, type(exc).__name__)
            else:
                _battletag_log.info("attempt=%d profile_click=uia", attempt)
                return
        x, y = rect.right - int(140 * scale), rect.top + int(48 * scale)
        _battletag_log.info("attempt=%d profile_click=coordinates x=%d y=%d", attempt, x, y)
        self._require_foreground(main.handle)
        self._click_battletag_point(x, y, bnet_pids)

    def _click_copy_battletag(self, control, bnet_pids):
        self._require_battlenet_foreground(bnet_pids)
        control.click_input(use_log=False)

    def _copy_battletag(self, action, deadline, cancel_event, attempt, layer):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or self._cancelled(cancel_event):
            return None, "cancelled" if self._cancelled(cancel_event) else "attempt_timeout"
        try:
            _battletag_log.info("attempt=%d layer=%d copy_started", attempt, layer)
            copied = WinClipboard().capture_copy_text(action, min(0.8, remaining), cancel_event)
        except _BattleTagAttemptFailed as exc:
            reason = str(exc)
        except Exception as exc:
            reason = type(exc).__name__
        else:
            tag = parse_battletag(copied) if copied else None
            reason = "valid_fresh_tag" if tag else ("fresh_text_invalid_tag" if copied else "no_fresh_text")
            _battletag_log.info("attempt=%d layer=%d result=%s", attempt, layer, reason)
            return tag, reason
        _battletag_log.info("attempt=%d layer=%d result=%s", attempt, layer, reason)
        return None, reason

    def _extract_battletag_attempt(self, main, bnet_pids, deadline, cancel_event, attempt):
        rect = main.rectangle()
        scale = self._dpi_scale(main.handle)
        started = time.monotonic()
        _battletag_log.info(
            "attempt=%d main_hwnd=%d rect=(%d,%d,%d,%d) dpi=%d",
            attempt, main.handle, rect.left, rect.top, rect.right, rect.bottom, round(scale * 96),
        )
        right_region = (max(rect.left, rect.right - int(360 * scale)), rect.top,
                        rect.right, min(rect.bottom, rect.top + int(200 * scale)))
        dropdown_region = (right_region[0], rect.top + int(50 * scale), right_region[2], right_region[3])
        before_handles = {window.handle for window in _battle_net_windows(_uia_windows(), bnet_pids, min_size=1)}
        before = _read_window(main, self._region_controls(main, right_region, min(deadline, started + 0.8), cancel_event))
        _battletag_log.info("attempt=%d profile_scan_ms=%d", attempt, round((time.monotonic() - started) * 1000))
        self._check_battletag_attempt(deadline, cancel_event)
        self._open_profile_menu(main, rect, scale, before, bnet_pids, attempt)
        if not self._wait(min(0.7, max(0, deadline - time.monotonic())), cancel_event):
            raise _BattleTagAttemptFailed("cancelled")
        self._check_battletag_attempt(deadline, cancel_event)

        foreground = self._foreground_hwnd()
        visible = _battle_net_windows(_uia_windows(), bnet_pids, min_size=1)
        popups = self._popup_windows(
            (window for window in visible if window.handle != main.handle),
            before_handles - {foreground}, rect, scale,
        )
        _battletag_log.info(
            "attempt=%d dropdown_hwnd=%s foreground_hwnd=%s foreground_owned=%s",
            attempt, ",".join(str(window.handle) for window in popups) or "none", foreground,
            self._is_battlenet_foreground(bnet_pids),
        )
        self._require_battlenet_foreground(bnet_pids)

        scan_started = time.monotonic()
        scan_deadline = min(deadline, scan_started + 0.9)
        snapshots = []
        for window in (*popups, main):
            with suppress(Exception):
                if window is main:
                    region = dropdown_region
                else:
                    pr = window.rectangle()
                    region = (pr.left, pr.top, pr.right, pr.bottom)
                snapshots.append(_read_window(window, self._region_controls(window, region, scan_deadline, cancel_event)))
        _battletag_log.info("attempt=%d dropdown_scan_ms=%d", attempt, round((time.monotonic() - scan_started) * 1000))
        self._check_battletag_attempt(deadline, cancel_event)
        self._require_battlenet_foreground(bnet_pids)

        previous_tags = {parse_battletag(text) for text in before.texts}
        copy_controls = []
        for snapshot in snapshots:
            inline = snapshot.window is main
            new_controls = [(control, info) for control, info in zip(snapshot.controls, snapshot.info)
                            if not inline or info not in before.info]
            copies = [control for control, info in new_controls if self._is_copy_control(control, info)]
            copy_controls.extend(copies)
            # Inline text needs evidence that the click opened a dropdown.
            if inline and not copies and not any(info["type"] in ("Menu", "MenuItem") for _, info in new_controls):
                continue
            for _, info in new_controls:
                tag = parse_battletag(info["name"]) or parse_battletag(info["text"])
                if info["type"] != "Edit" and tag and (not inline or tag not in previous_tags):
                    _battletag_log.info("attempt=%d layer=1 result=valid_dropdown_tag", attempt)
                    return tag
        _battletag_log.info("attempt=%d layer=1 result=no_dropdown_tag", attempt)

        layer2_reason = "copy_control_not_found"
        if not copy_controls:
            _battletag_log.info("attempt=%d layer=2 result=%s", attempt, layer2_reason)
        for control in copy_controls:
            self._check_battletag_attempt(deadline, cancel_event)
            tag, layer2_reason = self._copy_battletag(
                lambda: self._click_copy_battletag(control, bnet_pids), deadline, cancel_event, attempt, 2,
            )
            if tag:
                return tag

        self._check_battletag_attempt(deadline, cancel_event)
        if popups:
            popup = popups[0]
            pr, ps = popup.rectangle(), self._dpi_scale(popup.handle)
            x, y = pr.right - int(32 * ps), pr.top + int(28 * ps)
        else:
            x, y = rect.right - int(68 * scale), rect.top + int(105 * scale)
        _battletag_log.info("attempt=%d layer=3 copy_coordinates=(%d,%d)", attempt, x, y)
        tag, reason = self._copy_battletag(
            lambda: self._click_battletag_point(x, y, bnet_pids), deadline, cancel_event, attempt, 3,
        )
        if tag:
            return tag
        raise _BattleTagAttemptFailed(f"layer2={layer2_reason} layer3={reason}")

    def _check_battletag_attempt(self, deadline, cancel_event):
        if self._cancelled(cancel_event):
            raise _BattleTagAttemptFailed("cancelled")
        if time.monotonic() >= deadline:
            raise _BattleTagAttemptFailed("attempt_timeout")

    def _close_battletag_popup(self, bnet_pids):
        if self._is_battlenet_foreground(bnet_pids):
            foreground = self._foreground_hwnd()
            self._require_battlenet_foreground(bnet_pids)
            win_input.press_key(win_input.VK_ESCAPE)
            return foreground
        return None

    def _dismiss_remaining_popup(self, hwnd, bnet_pids, cancel_event):
        if not self._is_foreground(hwnd) or self._cancelled(cancel_event):
            return
        for window in _battle_net_windows(_uia_windows(), bnet_pids, min_size=1):
            if window.handle != hwnd:
                continue
            rect = window.rectangle()
            deadline = time.monotonic() + 0.8
            controls = self._region_controls(window, (rect.left, rect.top, rect.right, rect.bottom),
                                             deadline, cancel_event)
            snapshot = _read_window(window, controls)
            if snapshot.state.kind == WindowKind.NONE and not self._cancelled(cancel_event):
                dismiss = snapshot.select(("닫기", "close", "건너뛰기", "skip"), ("Button",))
                if dismiss is not None:
                    self._click(dismiss, hwnd, use_log=False)
                    _battletag_log.info("popup_dismissed hwnd=%d method=button", hwnd)
            return

    def extract_battletag(self, timeout=12.0, cancel_event=None) -> str | None:
        max_attempts = 5
        if timeout <= 0:
            _battletag_log.info("extraction_end result=invalid_budget")
            return None
        for attempt in range(1, max_attempts + 1):
            if self._cancelled(cancel_event):
                _battletag_log.info("extraction_end result=cancelled")
                return None
            acquisition_started = time.monotonic()
            try:
                bnet_pids = _battle_net_pids()
                main = self._wait_for_main_window(bnet_pids, acquisition_started + timeout, cancel_event)
            except Exception as exc:
                _battletag_log.info("attempt=%d result=main_window_error error=%s", attempt, type(exc).__name__)
                continue
            if main is None:
                reason = "cancelled" if self._cancelled(cancel_event) else "main_window_not_found"
                _battletag_log.info("attempt=%d extraction_end result=%s", attempt, reason)
                return None

            started = time.monotonic()
            deadline = started + timeout
            _battletag_log.info("attempt=%d/%d budget_sec=%.2f main_acquire_ms=%d",
                               attempt, max_attempts, timeout, round((started - acquisition_started) * 1000))
            tag = None
            try:
                if not self._ensure_foreground(main.handle, deadline=deadline, cancel_event=cancel_event):
                    self._check_battletag_attempt(deadline, cancel_event)
                    raise _BattleTagAttemptFailed("main_focus_failed")
                tag = self._extract_battletag_attempt(main, bnet_pids, deadline, cancel_event, attempt)
            except _BattleTagAttemptFailed as exc:
                reason = str(exc)
            except Exception as exc:
                reason = type(exc).__name__
            else:
                reason = "captured"
            popup_hwnd = None
            with suppress(Exception):
                popup_hwnd = self._close_battletag_popup(bnet_pids)
                _battletag_log.info("attempt=%d escape_hwnd=%s", attempt, popup_hwnd)
            _battletag_log.info("attempt=%d result=%s elapsed_ms=%d",
                               attempt, reason, round((time.monotonic() - started) * 1000))
            if self._cancelled(cancel_event):
                _battletag_log.info("extraction_end result=cancelled")
                return None
            if tag:
                return tag
            if attempt < max_attempts:
                if not self._wait(min(0.45, timeout), cancel_event):
                    _battletag_log.info("extraction_end result=cancelled")
                    return None
                if popup_hwnd and popup_hwnd != main.handle:
                    with suppress(Exception):
                        self._dismiss_remaining_popup(popup_hwnd, bnet_pids, cancel_event)
        _battletag_log.info("extraction_end result=attempts_exhausted attempts=%d", max_attempts)
        return None

    def fill_credentials(self, email, password, keep_logged_in=True, cancel_event=None):
        try:
            snapshot = self._wait_for_screen(None, 10, cancel_event)
            if snapshot is None:
                return False
            screen = detect_login_screen(snapshot.texts, snapshot.info)
            if screen == LoginScreen.UNKNOWN and self._account_is_displayed(snapshot, email):
                snapshot = self._wait_for_screen((LoginScreen.EMAIL, LoginScreen.PASSWORD, LoginScreen.COMBINED),
                                                 10, cancel_event)
                if snapshot is None:
                    return False
                screen = detect_login_screen(snapshot.texts, snapshot.info)
            if screen in (LoginScreen.PASSWORD, LoginScreen.UNKNOWN) and not self._account_is_displayed(snapshot, email):
                switch = snapshot.switch_account_control()
                if switch is None or self._cancelled(cancel_event) or not self._ensure_foreground(snapshot.window.handle):
                    return False
                self._click(switch, snapshot.window.handle)
                snapshot = self._wait_for_screen((LoginScreen.EMAIL, LoginScreen.COMBINED), 10, cancel_event)
                if snapshot is None:
                    return False
            email_control, password_control = snapshot.login_fields()
            if email_control is not None and password_control is None:
                hwnd = snapshot.window.handle
                if self._cancelled(cancel_event) or not self._ensure_foreground(hwnd):
                    return False
                self._set_text(email_control, email, hwnd, is_password=False)
                if self._cancelled(cancel_event):
                    return False
                button = snapshot.select(CONTINUE_LABELS, LOGIN_ACTION_TYPES)
                self._submit_form(button, email_control, hwnd)
                snapshot = self._wait_for_screen((LoginScreen.PASSWORD, LoginScreen.COMBINED),
                                                 12, cancel_event, require_submit=True)
                if snapshot is None:
                    return False
            elif snapshot.select(LOGIN_LABELS, LOGIN_ACTION_TYPES) is None:
                snapshot = self._wait_for_screen((LoginScreen.PASSWORD, LoginScreen.COMBINED),
                                                 10, cancel_event, require_submit=True)
                if snapshot is None:
                    return False
                if (detect_login_screen(snapshot.texts, snapshot.info) == LoginScreen.PASSWORD
                        and not self._account_is_displayed(snapshot, email)):
                    return False

            hwnd = snapshot.window.handle
            if self._cancelled(cancel_event) or not self._ensure_foreground(hwnd):
                return False
            email_control, password_control = snapshot.login_fields()
            if password_control is None:
                return False
            submit = snapshot.select(LOGIN_LABELS, LOGIN_ACTION_TYPES)
            if email_control is not None:
                self._set_text(email_control, email, hwnd, is_password=False)
            self._set_text(password_control, password, hwnd, is_password=True)
            if self._cancelled(cancel_event):
                return False
            if keep_logged_in:
                checkbox = snapshot.select(KEEP_LOGGED_IN_LABELS, ("CheckBox",), allow_contains=True)
                if checkbox is not None:
                    self._check_keep_logged_in(checkbox, hwnd)
            if self._cancelled(cancel_event):
                return False
            self._submit_form(submit, password_control, hwnd)
            return True
        except Exception:
            return False

    @staticmethod
    def _account_is_displayed(snapshot, email):
        target = email.strip().casefold()
        return any(address.casefold() == target for text in snapshot.texts for address in EMAIL_ADDRESS.findall(text))

    def _require_foreground(self, hwnd):
        if not hwnd or not self._is_foreground(hwnd):
            raise RuntimeError("Battle.net window is not foreground")

    def _click(self, control, hwnd, **options):
        self._require_foreground(hwnd)
        control.click_input(**options)

    def _check_keep_logged_in(self, checkbox, hwnd):
        try:
            if checkbox.get_toggle_state() != 0:
                return
        except Exception:
            return
        self._require_foreground(hwnd)
        try:
            checkbox.toggle()
        except Exception:
            self._click(checkbox, hwnd)

    def _submit_form(self, button, edit, hwnd):
        if button is not None:
            try:
                self._click(button, hwnd)
                return
            except Exception:
                pass
        self._require_foreground(hwnd)
        try:
            edit.set_focus()
        except Exception:
            pass
        self._require_foreground(hwnd)
        win_input.press_key(win_input.VK_RETURN)

    def _type_text_once(self, control, value, hwnd):
        # The default click targets the control's center. Disable logging so UIA does not read the edit's text.
        self._click(control, hwnd, use_log=False)
        time.sleep(0.06)
        self._require_foreground(hwnd)
        win_input.clear_text()
        time.sleep(0.05)
        self._require_foreground(hwnd)
        win_input.type_unicode(value)
        time.sleep(0.08)

    def _set_text(self, control, value, hwnd, *, is_password=False):
        self._type_text_once(control, value, hwnd)
        if is_password:
            return
        try:
            empty = control.get_value() == ""
        except Exception:
            return
        if empty:
            self._type_text_once(control, value, hwnd)


@dataclass(frozen=True)
class BattleTagBatchItem:
    account_id: str
    email: str
    nickname: str
    status: str
    battletag: str
    message: str


@dataclass
class BattleTagBatchResult:
    items: list[BattleTagBatchItem]
    cancelled: bool
    excluded_count: int = 0

    @property
    def extracted_count(self):
        return sum(item.status == "extracted" for item in self.items)

    @property
    def failed_count(self):
        return sum(item.status == "failed" for item in self.items)

    @property
    def verification_count(self):
        return sum(item.status == "verification_required" for item in self.items)

    @property
    def skipped_count(self):
        return sum(item.status == "skipped" for item in self.items)


class AutoLoginService:
    LOGIN_FORM_STATES = (WindowKind.LOGIN, WindowKind.VERIFICATION_REQUIRED)
    LOGIN_STATES = (WindowKind.MAIN_APP, *LOGIN_FORM_STATES)
    LOGIN_RESULTS = (WindowKind.MAIN_APP, WindowKind.VERIFICATION_REQUIRED)

    def __init__(self, store, session_manager, driver=None, process_closer=None, launcher=None, status_callback=None):
        self.store = store
        self.sessions = session_manager
        self.driver = driver or WinUIALoginDriver()
        self.process_closer = process_closer or process_manager.close_battlenet
        self.launcher = launcher or self._launch
        self.status = status_callback or (lambda message: None)
        self.cancel_event = threading.Event()
        self._verification_pending = False

    def cancel(self):
        self.cancel_event.set()

    @staticmethod
    def _launch(path):
        subprocess.Popen([str(path)])

    def _watch(self, timeout, target_kinds=None):
        targets = self.LOGIN_STATES if target_kinds is None else target_kinds
        until = time.monotonic() + timeout
        while not self.cancel_event.is_set():
            state = self.driver.inspect()
            if state.kind in targets and (state.kind != WindowKind.LOGIN or state.login_ready):
                return state
            remaining = until - time.monotonic()
            if remaining <= 0 or self.cancel_event.wait(min(0.2, remaining)):
                break
            if time.monotonic() >= until:
                break
        return WindowState(WindowKind.NONE)

    def _input_failure_message(self, fallback):
        if self.cancel_event.is_set():
            return "취소되었습니다."
        state = self.driver.inspect()
        if state.kind == WindowKind.VERIFICATION_REQUIRED:
            return self._verification_message(state)
        return fallback

    def _verification_message(self, state):
        self._verification_pending = True
        return state.detail or VERIFICATION_MESSAGE

    def switch_account(self, account, force_relogin=False, timeout=None, *,
                       _preserve_cancel=False, _backup_active=True, _status=None):
        if account.excluded:
            return False, EXCLUDED_ACCOUNT_MESSAGE
        if not _preserve_cancel:
            self.cancel_event.clear()
        self._verification_pending = False
        status = _status or self.status
        settings = self.store.load_settings()
        timeout = settings.login_timeout_sec if timeout is None else timeout
        try:
            if self.cancel_event.is_set(): return False, "취소되었습니다."
            status("Battle.net을 안전하게 종료하는 중…")
            if not self.process_closer(): return False, "Battle.net 프로세스가 종료되지 않았습니다."
            if self.cancel_event.is_set(): return False, "취소되었습니다."
            active = self.store.get_account(settings.last_active_account_id) if settings.last_active_account_id else None
            if _backup_active and active and settings.auto_backup_active_session and not force_relogin:
                self.sessions.save_session_snapshot(active.id, active.email)
                if hasattr(self.store, "mark_session_saved"):
                    self.store.mark_session_saved(active.id)
            if settings.last_active_account_id:
                settings.last_active_account_id = None
                if hasattr(self.store, "save_settings"):
                    self.store.save_settings(settings)
            if not force_relogin and self.sessions.has_snapshot(account.id):
                self.sessions.restore_session_snapshot(account.id)
            else:
                self.sessions.clear_live_auth_state()
            self.sessions.edit_battle_net_config(account.email, not force_relogin)
            install = detect_install_dir(settings.bnet_install_dir)
            if not install: return False, "Battle.net 설치 경로를 찾을 수 없습니다."
            if self.cancel_event.is_set(): return False, "취소되었습니다."
            status("Battle.net을 실행하고 로그인 창을 기다리는 중…")
            self.launcher(install / "Battle.net.exe")
            state = self._watch(timeout, self.LOGIN_FORM_STATES if force_relogin else self.LOGIN_STATES)
            if self.cancel_event.is_set():
                return False, "취소되었습니다."
            if state.kind == WindowKind.MAIN_APP:
                self.store.mark_login(account.id)
                settings.last_active_account_id = account.id
                if hasattr(self.store, "save_settings"):
                    self.store.save_settings(settings)
                return True, "저장된 세션으로 자동 로그인 완료!"
            if state.kind == WindowKind.VERIFICATION_REQUIRED:
                return False, self._verification_message(state)
            if state.kind != WindowKind.LOGIN:
                return False, "Battle.net 로그인 창을 찾지 못했습니다."
            password = self.store.get_password(account)
            if not password: return False, "저장된 비밀번호가 없습니다."
            status("Battle.net 로그인 창에 계정 정보를 입력하는 중…")
            if not self.driver.fill_credentials(account.email, password, settings.keep_logged_in, self.cancel_event):
                return False, self._input_failure_message("로그인 창 입력에 실패했습니다. Battle.net 창을 앞에 두고 다시 시도해 주세요.")
            status("Battle.net 로그인 결과를 기다리는 중…")
            state = self._watch(timeout, self.LOGIN_RESULTS)
            if self.cancel_event.is_set():
                return False, "취소되었습니다."
            if state.kind == WindowKind.VERIFICATION_REQUIRED:
                return False, self._verification_message(state)
            if state.kind == WindowKind.MAIN_APP:
                self.store.mark_login(account.id)
                settings.last_active_account_id = account.id
                if hasattr(self.store, "save_settings"):
                    self.store.save_settings(settings)
                return True, "로그인 완료!"
            return False, "로그인이 완료되지 않았습니다."
        except Exception as exc:
            return False, f"전환 중 오류: {exc}"

    def fill_open_login_window(self, account, timeout=10.0, *, _preserve_cancel=False):
        if account.excluded:
            return False, EXCLUDED_ACCOUNT_MESSAGE
        if not _preserve_cancel:
            self.cancel_event.clear()
        password = self.store.get_password(account)
        if not password: return False, "저장된 비밀번호가 없습니다."
        self.status("열려 있는 Battle.net 로그인 창을 찾는 중…")
        state = self._watch(timeout, self.LOGIN_FORM_STATES)
        if self.cancel_event.is_set():
            return False, "취소되었습니다."
        if state.kind == WindowKind.VERIFICATION_REQUIRED:
            return False, state.detail or VERIFICATION_MESSAGE
        if state.kind != WindowKind.LOGIN: return False, "열려 있는 Battle.net 로그인 창을 찾지 못했습니다."
        if self.driver.fill_credentials(account.email, password, self.store.load_settings().keep_logged_in, self.cancel_event):
            return True, "로그인 정보를 입력했습니다."
        return False, self._input_failure_message("로그인 창 입력에 실패했습니다.")

    def save_current_session(self, account, relaunch=False, *, _status=None, _cancellable=False):
        try:
            if _cancellable and self.cancel_event.is_set():
                return False, "취소되었습니다."
            (_status or self.status)("Battle.net을 종료하고 현재 세션을 저장하는 중…")
            if not self.process_closer(): return False, "Battle.net 프로세스가 종료되지 않았습니다."
            if _cancellable and self.cancel_event.is_set():
                return False, "세션 저장이 취소되었습니다."
            self.sessions.save_session_snapshot(account.id, account.email)
            self.store.mark_session_saved(account.id)
            if relaunch:
                install = detect_install_dir(self.store.load_settings().bnet_install_dir)
                if install: self.launcher(install / "Battle.net.exe")
            return True, "현재 세션을 저장했습니다."
        except Exception as exc:
            return False, f"세션 저장 중 오류: {exc}"

    def battletag_candidates(self, mode="unregistered", *, include_excluded=False):
        if mode not in ("unregistered", "all"):
            raise ValueError(f"Unknown BattleTag extraction mode: {mode}")
        return [
            account for account in self.store.list_accounts()
            if account.encrypted_password
            and (mode == "all" or not account.battletag.strip())
            and (include_excluded or not account.excluded)
        ]

    def _save_battletag(self, account, fill_empty_nickname=False):
        try:
            tag = self.driver.extract_battletag(cancel_event=self.cancel_event)
            if not tag:
                return None, "배틀태그를 읽지 못했습니다."
            updated = self.store.set_battletag(account.id, tag)
            if updated is None:
                return None, "저장할 계정을 찾지 못했습니다."
        except Exception as exc:
            return None, f"배틀태그 추출 또는 저장 중 오류: {exc}"
        if fill_empty_nickname:
            nickname = updated.nickname.strip().casefold()
            email = updated.email.casefold()
            if nickname in ("", email, email.partition("@")[0]):
                try:
                    updated = self.store.update_account(replace(updated, nickname=updated.battletag))
                except Exception as exc:
                    return updated, f"별명 저장 중 오류: {exc}"
        return updated, ""

    def extract_battletag_from_open_window(self, account, *, _preserve_cancel=False) -> tuple[bool, str]:
        if account.excluded:
            return False, EXCLUDED_ACCOUNT_MESSAGE
        if not _preserve_cancel:
            self.cancel_event.clear()
        self.status("열려 있는 Battle.net 창에서 배틀태그를 추출하는 중…")
        updated, message = self._save_battletag(account)
        if updated is not None:
            return True, f"{updated.email} 배틀태그를 저장했습니다. ({updated.battletag})"
        return False, "취소되었습니다." if self.cancel_event.is_set() else message

    def extract_battletags_batch(self, mode="unregistered", save_session=True, fill_empty_nickname=False,
                                timeout=None, progress_callback=None, *, _preserve_cancel=False
                                ) -> tuple[bool, str, BattleTagBatchResult]:
        if not _preserve_cancel:
            self.cancel_event.clear()
        candidates = self.battletag_candidates(mode, include_excluded=True)
        accounts = [account for account in candidates if not account.excluded]
        items = []

        def record(account, status, message):
            item = BattleTagBatchItem(
                account.id, account.email, account.nickname, status,
                account.battletag if status == "extracted" else "", message,
            )
            items.append(item)
            if progress_callback is not None:
                progress_callback(item)

        for idx, account in enumerate(accounts, 1):
            if self.cancel_event.is_set():
                break
            prefix = f"[{idx}/{len(accounts)}] {account.email}"

            def report(message):
                self.status(f"{prefix} {message}")

            report("로그인 중…")
            ok, message = self.switch_account(
                account, force_relogin=False, timeout=timeout,
                _preserve_cancel=True, _backup_active=save_session and idx == 1, _status=report,
            )
            if self.cancel_event.is_set():
                break
            if not ok:
                status = "verification_required" if self._verification_pending else "failed"
                record(account, status, message)
                report(message)
                continue

            report("배틀태그 추출 중…")
            updated, message = self._save_battletag(account, fill_empty_nickname)
            if updated is not None:
                _battletag_log.info("batch_item=%d/%d extraction_result=saved", idx, len(accounts))
                record(updated, "extracted", message or "배틀태그를 저장했습니다.")
            elif self.cancel_event.is_set():
                break
            else:
                _battletag_log.info("batch_item=%d/%d extraction_result=failed batch_continues=%s",
                                   idx, len(accounts), idx < len(accounts))
                record(account, "failed", message)
                report(message)
            if save_session and not self.cancel_event.is_set():
                saved, session_message = self.save_current_session(account, _status=report, _cancellable=True)
                if not saved:
                    item = items[-1]
                    items[-1] = replace(item, message=f"{item.message} {session_message}")
                    report(session_message)

        cancelled = self.cancel_event.is_set()
        if cancelled:
            for account in accounts[len(items):]:
                items.append(BattleTagBatchItem(account.id, account.email, account.nickname,
                                                "skipped", "", "작업이 취소되었습니다."))
        result = BattleTagBatchResult(items, cancelled, excluded_count=len(candidates) - len(accounts))
        title = "배틀태그 추출 취소" if cancelled else "배틀태그 추출 완료"
        summary = (f"{title} · 성공 {result.extracted_count}개 · 인증 필요 {result.verification_count}개"
                   f" · 실패 {result.failed_count}개 · 건너뜀 {result.skipped_count}개 · 제외 {result.excluded_count}개")
        return True, summary, result
