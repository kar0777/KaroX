"""Key names and typed text as the browser's key events."""

from __future__ import annotations

from typing import Any

from karox6.browser.cdp import BrowserError
from karox6.tools.base import split_keys

_NAMED = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "esc": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""),
    "space": (" ", "Space", 32, " "),
    "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
    "up": ("ArrowUp", "ArrowUp", 38, ""),
    "down": ("ArrowDown", "ArrowDown", 40, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "right": ("ArrowRight", "ArrowRight", 39, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
}
_MODIFIERS = {"alt": 1, "control": 2, "ctrl": 2, "meta": 4, "cmd": 4, "shift": 8}
_COMMANDS = {"a": "selectAll", "c": "copy", "v": "paste", "x": "cut", "z": "undo"}


def key_events(combo: str) -> list[dict[str, Any]]:
    """CDP key events for "Enter", "Control+A", "Shift+Tab", "F5", "a"."""
    mods, last = split_keys(combo)
    modifiers = 0
    for mod in mods:
        if mod.lower() not in _MODIFIERS:
            raise BrowserError(f"unknown modifier {mod!r}")
        modifiers |= _MODIFIERS[mod.lower()]
    lowered = last.lower()
    commands: list[str] = []
    if lowered in _NAMED:
        key, code, vk, text = _NAMED[lowered]
    elif len(lowered) > 1 and lowered[0] == "f" and lowered[1:].isdigit():
        number = int(lowered[1:])
        key, code, vk, text = f"F{number}", f"F{number}", 111 + number, ""
    elif len(last) == 1:
        key = last
        code, vk = _key_code(last)
        text = "" if modifiers & (1 | 2 | 4) else last
        if modifiers & (2 | 4) and lowered in _COMMANDS:
            commands = [_COMMANDS[lowered]]
    else:
        raise BrowserError(f"unknown key {last!r}")
    down: dict[str, Any] = {
        "type": "keyDown" if text else "rawKeyDown",
        "key": key,
        "code": code,
        "windowsVirtualKeyCode": vk,
        "modifiers": modifiers,
    }
    if text:
        down["text"] = text
    if commands:
        down["commands"] = commands
    up = {
        "type": "keyUp",
        "key": key,
        "code": code,
        "windowsVirtualKeyCode": vk,
        "modifiers": modifiers,
    }
    return [down, up]


def _key_code(char: str) -> tuple[str, int]:
    """The code and number of the US keyboard's key for a letter or digit."""
    if not (char.isascii() and char.isalnum()):
        return "", 0
    return f"{'Key' if char.isalpha() else 'Digit'}{char.upper()}", ord(char.upper())


def typed_events(char: str) -> list[dict[str, Any]]:
    """The key press that types ``char``."""
    if char in ("\n", "\t", " "):
        return key_events({"\n": "Enter", "\t": "Tab", " ": "Space"}[char])
    code, number = _key_code(char)
    press = {
        "key": char,
        "code": code,
        "windowsVirtualKeyCode": number,
        "modifiers": 8 if number and char.isupper() else 0,
    }
    return [{"type": "keyDown", "text": char, **press}, {"type": "keyUp", **press}]
