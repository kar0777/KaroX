"""Copying and pasting: clipboard tools, long pastes, the draft."""

from __future__ import annotations

import ctypes
import subprocess
import sys
import time
from pathlib import Path

import pytest
from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.keys import Keys
from tests.chat_kit import chat
from tests.clip_tools import FakeWin32, restore, snapshot
from tests.scripted import Turn

from karox6 import clipboard, clipboard_windows, tui_input
from karox6.tui_paste import PasteChunks


@pytest.fixture
def win32(monkeypatch: pytest.MonkeyPatch) -> FakeWin32:
    fake = FakeWin32()
    monkeypatch.setattr(clipboard_windows, "_win32", lambda: fake)
    monkeypatch.setattr(clipboard_windows, "_OPEN_PAUSE", 0)
    return fake


def test_windows_write_opens_the_clipboard_with_an_owner_window(win32: FakeWin32) -> None:
    clipboard_windows.windows_text_set("Привет")
    assert win32.formats[13].decode("utf-16-le") == "Привет\x00"
    assert "OpenClipboard(hwnd)" in win32.log
    assert "OpenClipboard(NULL)" not in win32.log
    assert win32.log.index("CloseClipboard") < win32.log.index("DestroyWindow")
    assert "GlobalFree" not in win32.log  # the clipboard owns the memory now
    assert not win32.is_open
    assert win32.leaked() == set()


@pytest.mark.parametrize("fault", ["open", "empty", "set", "lock", "alloc", "window"])
def test_windows_write_cleans_up_whichever_call_fails(win32: FakeWin32, fault: str) -> None:
    win32.fail.add(fault)
    with pytest.raises(clipboard.ClipboardError):
        clipboard_windows.windows_text_set("x")
    assert not win32.is_open
    assert win32.leaked() == set()


def test_windows_open_is_retried_while_another_program_holds_the_clipboard(
    win32: FakeWin32,
) -> None:
    win32.open_failures = 3
    clipboard_windows.windows_text_set("late")
    assert win32.formats[13].decode("utf-16-le") == "late\x00"


def test_windows_read_ends_at_the_first_nul_and_closes_the_clipboard(win32: FakeWin32) -> None:
    win32.formats[13] = "Привет\0XYZ\0".encode("utf-16-le")
    assert clipboard_windows.windows_text_get() == "Привет"
    win32.formats[13] = b"\0\0\0\0"
    assert clipboard_windows.windows_text_get() == ""
    win32.formats.clear()  # an image-only clipboard has no text
    assert clipboard_windows.windows_text_get() is None
    assert not win32.is_open


def test_windows_picture_read_closes_the_clipboard_even_for_a_damaged_bitmap(
    win32: FakeWin32,
) -> None:
    win32.formats[8] = b"damaged"
    with pytest.raises(clipboard.ClipboardError, match="damaged"):
        clipboard_windows.windows_png()
    assert not win32.is_open
    win32.formats[win32.user32.RegisterClipboardFormatW("PNG")] = b"\x89PNG data"
    assert clipboard_windows.windows_png() == b"\x89PNG data"


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 prototypes")
def test_win32_calls_are_typed_for_64_bit_handles_and_not_set_on_the_shared_dll() -> None:
    api = clipboard_windows._win32()
    voidp = ctypes.c_void_p
    for fn in (
        api.user32.OpenClipboard,
        api.user32.GetClipboardData,
        api.user32.SetClipboardData,
        api.user32.CreateWindowExW,
        api.user32.DestroyWindow,
        api.kernel32.GlobalAlloc,
        api.kernel32.GlobalLock,
        api.kernel32.GlobalUnlock,
        api.kernel32.GlobalFree,
        api.kernel32.GlobalSize,
    ):
        assert fn.argtypes is not None, fn.__name__
    assert api.user32.OpenClipboard.argtypes == [voidp]
    assert api.user32.SetClipboardData.restype is voidp
    assert api.kernel32.GlobalLock.restype is voidp
    windll = ctypes.windll  # type: ignore[attr-defined]
    assert windll.user32.SetClipboardData.argtypes is None


def test_snapshot_and_restore_give_back_text_and_picture(win32: FakeWin32) -> None:
    """The tools the opt-in real-clipboard test relies on, proven on the fake: whatever
    the test writes in between, the clipboard ends as it was, formats and all."""
    clipboard_windows.windows_text_set("my own text")
    png = win32.user32.RegisterClipboardFormatW("PNG")
    owner, ours = clipboard_windows._owner_window(win32)
    clipboard_windows._open_clipboard(win32.user32, owner)
    handle = win32.kernel32.GlobalAlloc(0x42, 6)
    ctypes.memmove(win32.kernel32.GlobalLock(handle), b"\x89PNGxx", 6)
    win32.user32.SetClipboardData(png, handle)
    win32.user32.CloseClipboard()
    win32.user32.DestroyWindow(owner)
    assert ours
    before = dict(win32.formats)
    saved = snapshot(win32)
    assert {fmt for fmt, _ in saved} == {13, png}
    clipboard_windows.windows_text_set("karox6 test text")  # what the real test writes in between
    assert win32.formats != before
    restore(win32, saved)
    assert win32.formats == before
    restore(win32, [])  # an empty clipboard comes back empty
    assert win32.formats == {}
    assert win32.leaked() == set()


def test_wl_paste_asks_for_text_and_the_next_tool_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def run(command: list[str]) -> bytes | None:
        calls.append(command)
        return None if command[0] == "wl-paste" else b"from xclip"

    monkeypatch.setattr(clipboard.sys, "platform", "linux")
    monkeypatch.setattr(clipboard.shutil, "which", lambda name: name)
    monkeypatch.setattr(clipboard, "_run", run)
    assert clipboard.grab_text() == "from xclip"
    assert calls[0] == ["wl-paste", "--type", "text", "--no-newline"]
    assert calls[1][0] == "xclip"
    monkeypatch.setattr(clipboard, "_run", lambda _c: None)
    assert clipboard.grab_text() is None  # tools there, nothing as text on the clipboard


def test_clipboard_tools_never_leave_us_waiting_on_a_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, dict[str, object]] = {}

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        seen[command[0]] = kwargs
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(clipboard.subprocess, "run", fake_run)
    clipboard._pipe(["wl-copy"], b"x")
    clipboard._pipe(["xclip", "-selection", "clipboard"], b"x")
    assert seen["wl-copy"]["stderr"] is subprocess.DEVNULL
    assert seen["xclip"]["stderr"] is not subprocess.PIPE
    for kwargs in seen.values():
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert not kwargs.get("capture_output")


def test_a_tool_whose_background_server_holds_our_pipes_does_not_block_copy() -> None:
    """wl-copy and xclip fork a server that outlives them with the same output handles;
    waiting for those handles to close would wait for the server."""
    script = (
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'], close_fds=False)\n"
    )
    started = time.monotonic()
    clipboard._pipe([sys.executable, "-c", script], b"text")
    assert time.monotonic() - started < 2.0


@pytest.mark.parametrize("arg", ["²", "-1", "9" * 5000, "1.5", "٣", "1 2", "0x1"])
def test_copy_with_a_strange_argument_shows_usage_and_the_chat_goes_on(
    tmp_path: Path, arg: str
) -> None:
    copied: list[str] = []
    _, _, term, _ = chat(
        tmp_path,
        [Turn(text="an answer")],
        ["hi", f"/copy {arg}", "/copy", "/quit"],
        copy_to_clipboard=lambda text: copied.append(text) or "fake",
    )
    assert "usage: /copy" in term.text
    assert copied == ["an answer"]  # the plain /copy after it still works


def test_expand_is_one_pass_a_pasted_label_stays_literal() -> None:
    pastes = PasteChunks()
    first = "\n".join(f"first {i}" for i in range(30))
    label = pastes.offer(first)
    second = "\n".join(f"second {i}" for i in range(1000)) + f"\nmentions {label}"
    other = pastes.offer(second)
    assert other != label
    assert pastes.expand(f"{label} then {other}") == f"{first} then {second}"


def test_a_short_paste_spelling_a_live_label_stays_literal() -> None:
    pastes = PasteChunks()
    label = pastes.offer("\n".join(f"first {i}" for i in range(30)))
    shown = pastes.offer(f"see {label}")  # small, but it contains a label of this draft
    assert shown != f"see {label}"
    assert pastes.expand(shown) == f"see {label}"


def _presses(text: str) -> list[KeyPress]:
    out = []
    for char in text:
        if char == "\n":
            out.append(KeyPress(Keys.ControlJ, "\n"))
        elif char == "\r":
            out.append(KeyPress(Keys.ControlM, "\r"))
        else:
            out.append(KeyPress(char, char))
    return out


class _ScriptedInput:
    """An Input stand-in: ``read_keys`` hands out the next scripted batch."""

    def __init__(self, *batches: str) -> None:
        self.batches = [_presses(b) for b in batches]
        self.closed = False

    def read_keys(self) -> list[KeyPress]:
        return self.batches.pop(0) if self.batches else []

    def flush_keys(self) -> list[KeyPress]:
        return []


def _summary(keys: list[KeyPress]) -> list[tuple[object, str | None]]:
    return [(p.key, p.data) for p in keys]


def _merge(keys, hot):
    """The presses that go on, and whether a merged paste is still open."""
    batch = tui_input.merge_batch(keys, hot)
    return batch.out, batch.open


def test_a_literal_end_marker_inside_a_paste_loses_and_reorders_nothing() -> None:
    merge = _merge
    keys = _presses("abc[201~def\r")
    out, _ = merge(keys, hot=False)
    assert out == keys  # short typing: untouched, in order
    out, _ = merge(_presses("abc[201~def\r"), hot=True)
    assert [p.data for p in out] == ["abc[201~def\r"]  # one paste, text intact
    # the real marker, with the Enter that submits after it
    out, still_open = merge(_presses("x" * 40 + "[201~\r"), hot=False)
    assert _summary(out) == [(Keys.BracketedPaste, "x" * 40), (Keys.ControlM, "\r")]
    assert not still_open


def test_an_end_marker_cut_by_a_read_boundary_is_not_left_in_the_text() -> None:
    inner = _ScriptedInput("x" * 40 + "[20", "1~\r")
    wrapped = tui_input._CoalescingInput(inner)  # type: ignore[arg-type]
    assert wrapped.read_keys() == []  # the paste waits: its end may be in the next read
    out = wrapped.read_keys()
    assert _summary(out) == [(Keys.BracketedPaste, "x" * 40), (Keys.ControlM, "\r")]


def test_a_paste_waits_for_the_quiet_flush_and_a_held_prefix_is_released() -> None:
    inner = _ScriptedInput("y" * 40)
    wrapped = tui_input._CoalescingInput(inner)  # type: ignore[arg-type]
    assert wrapped.read_keys() == []
    assert _summary(wrapped.flush_keys()) == [(Keys.BracketedPaste, "y" * 40)]
    typed = tui_input._CoalescingInput(_ScriptedInput("ab[2"))  # type: ignore[arg-type]
    assert typed.read_keys() == _presses("ab")  # "[2" might start a marker: held
    assert typed.flush_keys() == _presses("[2")  # nothing followed: it was typing
    bracket = tui_input._CoalescingInput(_ScriptedInput("a["))  # type: ignore[arg-type]
    assert bracket.read_keys() == _presses("a[")  # a lone bracket never waits


def test_the_paste_end_marker_also_ends_the_hot_window() -> None:
    inner = _ScriptedInput("x" * 40, "tail[201~", "\r")  # a paste over two reads, then Enter
    wrapped = tui_input._CoalescingInput(inner)  # type: ignore[arg-type]
    assert wrapped.read_keys() == []
    assert _summary(wrapped.read_keys()) == [(Keys.BracketedPaste, "x" * 40 + "tail")]
    assert _summary(wrapped.read_keys()) == [(Keys.ControlM, "\r")]  # submits at once


def test_conpty_hands_the_markers_over_as_an_escape_press_and_it_goes_with_them() -> None:
    """The Escape would wait to join the next key: an Enter right after a paste would
    arrive as Alt+Enter, a new line, instead of sending the message."""
    esc = KeyPress(Keys.Escape, "\x1b")
    inner = _ScriptedInput()
    inner.batches = [[*_presses("x" * 40), esc, *_presses("[201~")], _presses("\r")]
    wrapped = tui_input._CoalescingInput(inner)  # type: ignore[arg-type]
    assert _summary(wrapped.read_keys()) == [(Keys.BracketedPaste, "x" * 40)]
    assert _summary(wrapped.read_keys()) == [(Keys.ControlM, "\r")]
    head = [esc, *_presses("[200~a\nb\nc")]
    assert _summary(_merge(head, hot=False)[0]) == [(Keys.BracketedPaste, "a\nb\nc")]
    assert _merge([esc, *_presses("hi")], hot=False)[0] == [
        esc,
        *_presses("hi"),
    ]  # a real Escape stays a key


def test_a_paste_is_handed_over_before_the_key_that_follows_it() -> None:
    inner = _ScriptedInput("z" * 40)
    wrapped = tui_input._CoalescingInput(inner)  # type: ignore[arg-type]
    assert wrapped.read_keys() == []
    inner.batches.append([KeyPress(Keys.ControlC, "\x03")])
    out = wrapped.read_keys()
    assert _summary(out) == [(Keys.BracketedPaste, "z" * 40), (Keys.ControlC, "\x03")]


def test_the_burst_heuristics_are_for_the_windows_console_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inner = _ScriptedInput()
    monkeypatch.setattr(tui_input, "_windows_console", lambda: False)
    assert tui_input.coalescing_input(inner) is inner  # type: ignore[arg-type]
    monkeypatch.setattr(tui_input, "_windows_console", lambda: True)
    assert tui_input.coalescing_input(inner) is not inner  # type: ignore[arg-type]
