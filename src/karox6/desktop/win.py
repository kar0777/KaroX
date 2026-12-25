"""Windows: which app owns a window, and input posted to a window's message queue.

Posted messages reach one window without moving the user's pointer or keyboard focus:
nothing here calls SendInput, SetForegroundWindow, SetFocus or similar.
"""

from __future__ import annotations

import contextlib
import ctypes
import sys
import time
from collections.abc import Iterator
from ctypes import wintypes as w
from functools import cache
from pathlib import PureWindowsPath
from typing import Any

from karox6.tools.base import split_keys

if sys.platform != "win32":  # pragma: no cover - imported only on Windows
    raise ImportError("Windows-only")

WM_KEYDOWN, WM_KEYUP, WM_CHAR = 0x0100, 0x0101, 0x0102
WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0104, 0x0105
WM_CLOSE = 0x0010
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN, WM_LBUTTONUP, WM_LBUTTONDBLCLK = 0x0201, 0x0202, 0x0203
WM_RBUTTONDOWN, WM_RBUTTONUP = 0x0204, 0x0205
WM_MOUSEWHEEL = 0x020A
MK_LBUTTON, MK_RBUTTON = 0x0001, 0x0002
WHEEL_DELTA = 120
CWP_SKIPINVISIBLE, CWP_SKIPTRANSPARENT = 0x0001, 0x0004
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GA_ROOT = 2

VK = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "control": 0x11,
    "ctrl": 0x11,
    "alt": 0x12,
    "escape": 0x1B,
    "esc": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "arrowleft": 0x25,
    "left": 0x25,
    "arrowup": 0x26,
    "up": 0x26,
    "arrowright": 0x27,
    "right": 0x27,
    "arrowdown": 0x28,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "+": 0x6B,  # the number block's: no Shift needed
    **{f"f{n}": 0x6F + n for n in range(1, 13)},
}
EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", w.DWORD),
        ("flags", w.DWORD),
        ("hwndActive", w.HWND),
        ("hwndFocus", w.HWND),
        ("hwndCapture", w.HWND),
        ("hwndMenuOwner", w.HWND),
        ("hwndMoveSize", w.HWND),
        ("hwndCaret", w.HWND),
        ("rcCaret", w.RECT),
    ]


@cache
def _api() -> Any:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    hwnd, point = w.HWND, w.POINT
    for name, args, result in (
        ("PostMessageW", [hwnd, w.UINT, w.WPARAM, w.LPARAM], w.BOOL),
        ("GetWindowThreadProcessId", [hwnd, ctypes.POINTER(w.DWORD)], w.DWORD),
        ("GetGUIThreadInfo", [w.DWORD, ctypes.POINTER(GUITHREADINFO)], w.BOOL),
        ("GetAncestor", [hwnd, w.UINT], hwnd),
        ("IsWindow", [hwnd], w.BOOL),
        ("IsChild", [hwnd, hwnd], w.BOOL),
        ("GetWindowTextLengthW", [hwnd], ctypes.c_int),
        ("GetWindowTextW", [hwnd, w.LPWSTR, ctypes.c_int], ctypes.c_int),
        ("IsHungAppWindow", [hwnd], w.BOOL),
        ("ScreenToClient", [hwnd, ctypes.POINTER(point)], w.BOOL),
        ("ChildWindowFromPointEx", [hwnd, point, w.UINT], hwnd),
        ("MapVirtualKeyW", [w.UINT, w.UINT], w.UINT),
        ("VkKeyScanW", [w.WCHAR], ctypes.c_short),
    ):
        func = getattr(user32, name)
        func.argtypes, func.restype = args, result
    for name, args, result in (
        ("GetWindowDpiAwarenessContext", [hwnd], ctypes.c_void_p),
        ("SetThreadDpiAwarenessContext", [ctypes.c_void_p], ctypes.c_void_p),
        ("PhysicalToLogicalPointForPerMonitorDPI", [hwnd, ctypes.POINTER(point)], w.BOOL),
    ):
        func = getattr(user32, name, None)
        if func is not None:
            func.argtypes, func.restype = args, result
    kernel32.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel32.OpenProcess.restype = w.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        w.HANDLE,
        w.DWORD,
        w.LPWSTR,
        ctypes.POINTER(w.DWORD),
    ]
    kernel32.CloseHandle.argtypes = [w.HANDLE]
    return user32, kernel32


def alive(hwnd: int) -> bool:
    return bool(_api()[0].IsWindow(hwnd))


def inside(root: int, hwnd: int) -> bool:
    """``hwnd`` is the window ``root`` or one of its child windows."""
    return hwnd == root or bool(_api()[0].IsChild(root, hwnd))


def hung(hwnd: int) -> bool:
    return bool(_api()[0].IsHungAppWindow(hwnd))


def title_of(hwnd: int) -> str:
    user32 = _api()[0]
    size = user32.GetWindowTextLengthW(hwnd)
    buffer = ctypes.create_unicode_buffer(max(size, 0) + 1)
    user32.GetWindowTextW(hwnd, buffer, len(buffer))
    return buffer.value.strip()


def close_window(hwnd: int) -> None:
    """What the title bar's X does: the app may ask to save first."""
    _post(hwnd, WM_CLOSE, 0, 0)


def process_of(hwnd: int) -> tuple[int, str]:
    """The owning process id and its executable's file name ("" when hidden from us)."""
    user32, kernel32 = _api()
    pid = w.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return pid.value, ""
    try:
        size = w.DWORD(1024)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return pid.value, ""
        return pid.value, PureWindowsPath(buffer.value).name
    finally:
        kernel32.CloseHandle(handle)


def focus_target(hwnd: int) -> int:
    """The control that has the keyboard focus inside the window's thread (the window
    need not be in front), else the window itself."""
    user32 = _api()[0]
    thread = user32.GetWindowThreadProcessId(hwnd, None)
    info = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
    if thread and user32.GetGUIThreadInfo(thread, ctypes.byref(info)) and info.hwndFocus:
        focused = int(info.hwndFocus)
        if user32.GetAncestor(focused, GA_ROOT) == user32.GetAncestor(hwnd, GA_ROOT):
            return focused
    return hwnd


def child_at(hwnd: int, x: int, y: int) -> tuple[int, int, int]:
    """The deepest child window under screen point (x, y) in physical pixels, and the
    point in that child's client coordinates (in its own DPI scaling)."""
    user32 = _api()[0]
    target = hwnd
    for _ in range(32):  # nesting depth: bounded against odd parent loops
        with _scale_of(target):
            local = _client_point(target, x, y)
            child = user32.ChildWindowFromPointEx(
                target, w.POINT(*local), CWP_SKIPINVISIBLE | CWP_SKIPTRANSPARENT
            )
        if not child or int(child) == int(target):
            return target, *local
        target = int(child)
    with _scale_of(target):
        return target, *_client_point(target, x, y)


@contextlib.contextmanager
def _scale_of(hwnd: int) -> Iterator[None]:
    """This thread counts pixels as the window does: a DPI-unaware window on a 150%
    display counts in smaller, scaled ones."""
    user32 = _api()[0]
    getter = getattr(user32, "GetWindowDpiAwarenessContext", None)
    setter = getattr(user32, "SetThreadDpiAwarenessContext", None)
    previous = setter(getter(hwnd)) if getter and setter else None
    try:
        yield
    finally:
        if previous and setter:
            setter(previous)


def _client_point(hwnd: int, x: int, y: int) -> tuple[int, int]:
    """Physical screen pixels to client coordinates, within ``_scale_of`` the window."""
    user32 = _api()[0]
    point = w.POINT(*_logical_screen(hwnd, x, y))
    user32.ScreenToClient(hwnd, ctypes.byref(point))
    return point.x, point.y


def _lparam(x: int, y: int) -> int:
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def _post(hwnd: int, message: int, wparam: int, lparam: int) -> None:
    if not _api()[0].PostMessageW(hwnd, message, wparam, lparam):
        raise OSError(ctypes.get_last_error(), "the window did not take the message")


def click(hwnd: int, x: int, y: int, *, button: str = "left", double: bool = False) -> int:
    """A click at screen point (x, y) on the window's control there; returns that
    control's handle."""
    target, cx, cy = child_at(hwnd, x, y)
    where = _lparam(cx, cy)
    if button == "right":
        down, up, held = WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON
    else:
        down, up, held = WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON
    _post(target, WM_MOUSEMOVE, 0, where)
    _post(target, down, held, where)
    _post(target, up, 0, where)
    if double:
        _post(target, WM_LBUTTONDBLCLK if button == "left" else down, held, where)
        _post(target, up, 0, where)
    return target


def wheel(hwnd: int, x: int, y: int, clicks: int) -> None:
    """Mouse-wheel clicks at screen point (x, y): positive scrolls up."""
    target, _cx, _cy = child_at(hwnd, x, y)
    delta = max(-32767, min(32767, clicks * WHEEL_DELTA)) & 0xFFFF
    _post(target, WM_MOUSEWHEEL, delta << 16, _lparam(*_logical_screen(target, x, y)))


def _logical_screen(hwnd: int, x: int, y: int) -> tuple[int, int]:
    """A physical screen point as the window counts screen points (DPI-unaware
    windows count in scaled pixels)."""
    user32 = _api()[0]
    point = w.POINT(x, y)
    convert = getattr(user32, "PhysicalToLogicalPointForPerMonitorDPI", None)
    if convert is not None:
        convert(hwnd, ctypes.byref(point))
    return point.x, point.y


def type_text(target: int, text: str) -> None:
    """Characters as WM_CHAR, one UTF-16 unit at a time (emoji go as surrogate pairs)."""
    data = text.replace("\r\n", "\n").replace("\n", "\r").encode("utf-16-le")
    for index in range(0, len(data), 2):
        _post(target, WM_CHAR, int.from_bytes(data[index : index + 2], "little"), 1)
    time.sleep(0)  # let the queue be read before whatever comes next


def key_codes(combo: str) -> tuple[list[int], int]:
    """("Control+S") -> ([VK_CONTROL], VK_S); raises ValueError for an unknown key."""
    mods, key = split_keys(combo)
    modifiers = []
    for mod in mods:
        code = VK.get(mod.lower())
        if code not in (0x10, 0x11, 0x12):
            raise ValueError(f"unknown modifier {mod!r} (use Control, Alt or Shift)")
        modifiers.append(code)
    lower = key.lower()
    if lower in VK:
        return modifiers, VK[lower]
    if len(key) == 1 and key.isascii() and key.isalnum():
        return modifiers, ord(key.upper())  # these keys have one number on every layout
    if len(key) == 1:
        scan = _api()[0].VkKeyScanW(key)
        if scan != -1:
            return modifiers, scan & 0xFF
    raise ValueError(f"unknown key {key!r}")


def press(target: int, combo: str) -> None:
    """A key or combination posted as key messages. Posting cannot hold a modifier down
    for real, so apps that check the keyboard state may see only the plain key."""
    user32 = _api()[0]
    modifiers, key = key_codes(combo)
    alt = 0x12 in modifiers
    down, up = (WM_SYSKEYDOWN, WM_SYSKEYUP) if alt else (WM_KEYDOWN, WM_KEYUP)

    def lparam(code: int, release: bool) -> int:
        scan = int(user32.MapVirtualKeyW(code, 0)) & 0xFF
        value = 1 | (scan << 16)
        if code in EXTENDED:
            value |= 1 << 24
        if alt:
            value |= 1 << 29
        if release:
            value |= (1 << 30) | (1 << 31)
        return value

    for code in modifiers:
        _post(target, down, code, lparam(code, False))
    _post(target, down, key, lparam(key, False))
    _post(target, up, key, lparam(key, True))
    for code in reversed(modifiers):
        _post(target, up, code, lparam(code, True))
