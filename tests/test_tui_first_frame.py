"""The first frame, painted before the app starts."""

from __future__ import annotations

import atexit
import io
import os
import sys
from pathlib import Path

import pytest
from tests.tui_text_kit import GLYPH

from karox6 import splash


def frame_args(**changes):
    values = {
        "version": "6.0.0",
        "model": "some-model",
        "provider": "openai-chat",
        "workspace": Path.cwd(),
        "approval_mode": "ask",
        "context_window": 400_000,
        "encoding": "utf-8",
        "rows": 30,
        "columns": 100,
    }
    values.update(changes)
    return values


def test_first_frame_puts_card_bar_and_prompt_where_the_app_draws_them():
    frame = splash.first_frame(**frame_args())
    assert frame is not None
    assert frame.startswith(splash.ENTER_ALTERNATE + "\x1b[H\x1b[2J")
    assert frame.count(splash.ENTER_ALTERNATE) == 1
    assert splash.LEAVE_ALTERNATE not in frame
    assert "Type a task to start." in frame
    rows = {n: frame.index(f"\x1b[{n};1H") for n in (27, 28, 29, 30)}
    # the input box (rows 27-29: its top, the prompt line, its lower edge with the keys)
    # and the status bar below it (row 30), where the app draws them
    assert (
        rows[27] < frame.index("╭", rows[27]) < rows[28] < frame.rindex(GLYPH["prompt"]) < rows[29]
    )
    assert rows[29] < frame.index("enter", rows[29]) < frame.index("send", rows[29]) < rows[30]
    assert rows[30] < frame.rindex("approvals") < frame.rindex("ask")
    assert frame.endswith(f"\x1b[28;{len(GLYPH['prompt']) + 3}H")  # the cursor: after "│ › "


@pytest.mark.parametrize(
    "changes",
    [
        {"rows": 10},  # the card would not fit above the bar and the prompt
        {"columns": 15},
        {"model": "模型"},  # widths that need tables: the app draws it itself
        {"workspace": Path("C:/проекты/日本語")},
    ],
)
def test_first_frame_is_not_painted_when_it_could_not_be_exact(changes):
    assert splash.first_frame(**frame_args(**changes)) is None


def test_the_painted_frame_is_given_back_exactly_once(monkeypatch):
    written = []
    monkeypatch.setattr(splash, "_vt_write", lambda _stream, text: written.append(text) or True)
    shown = splash.Splash(io.StringIO())
    assert shown.take_over() is True  # the app takes the alternate screen as it is
    assert shown.take_over() is False
    shown.close()
    assert written == []  # the app leaves the screen itself
    # the app never started: the splash leaves the alternate screen, once
    shown = splash.Splash(io.StringIO())
    shown.close()
    shown.close()
    assert written == [splash.LEAVE_ALTERNATE]


@pytest.mark.skipif(sys.platform == "win32", reason="the line mode of a POSIX terminal")
def test_keys_typed_under_the_first_frame_stay_as_typed():
    import pty
    import termios

    master, slave = pty.openpty()
    try:
        found = termios.tcgetattr(slave)
        assert found[3] & termios.ECHO  # a new terminal: line mode, echo, CR read as LF
        assert found[3] & termios.ICANON
        assert found[0] & termios.ICRNL
        restore = splash._quiet_input(slave)
        assert restore is not None
        quiet = termios.tcgetattr(slave)
        assert not quiet[3] & (termios.ECHO | termios.ICANON)
        assert not quiet[0] & termios.ICRNL
        assert quiet[3] & termios.ISIG  # Ctrl+C still interrupts the start
        os.write(master, b"hello\r")
        assert os.read(slave, 64) == b"hello\r"  # at once, and Enter is still Enter
        os.set_blocking(master, False)
        with pytest.raises(BlockingIOError):  # nothing was echoed over the frame
            os.read(master, 64)
        restore()
        restored = termios.tcgetattr(slave)
        pendin = getattr(termios, "PENDIN", 0)  # macOS marks pending input after a mode switch
        restored[3] &= ~pendin
        found[3] &= ~pendin
        assert restored == found
    finally:
        os.close(master)
        os.close(slave)


def test_input_mode_is_left_alone_where_it_cannot_be_read():
    # not a terminal (or Windows, where a console queues key events as they are)
    with open(os.devnull, "rb") as not_a_terminal:
        assert splash._quiet_input(not_a_terminal.fileno()) is None


def test_the_input_mode_comes_back_on_every_close(monkeypatch):
    monkeypatch.setattr(splash, "_vt_write", lambda _stream, _text: True)
    restored = []
    shown = splash.Splash(io.StringIO(), lambda: restored.append(True))
    assert shown.take_over() is True
    assert restored == []  # the app reads keys in the mode the frame set
    shown.close()  # the app has ended and put back the mode it found: the frame's
    shown.close()  # and again at exit
    assert restored == [True, True]


class _Window(io.StringIO):
    def fileno(self) -> int:
        return 1


@pytest.mark.parametrize("written", [True, False])
def test_show_sets_the_input_mode_only_for_a_painted_frame(monkeypatch, written):
    for name in ("NO_COLOR", "KAROX_NO_SPLASH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(splash, "_is_terminal", lambda _stream: True)
    monkeypatch.setattr(splash.os, "get_terminal_size", lambda _fd: os.terminal_size((100, 30)))
    monkeypatch.setattr(splash, "_vt_write", lambda _stream, _text: written)
    restored = []
    monkeypatch.setattr(splash, "_quiet_input", lambda: lambda: restored.append(True))
    args = frame_args()
    del args["encoding"], args["rows"], args["columns"]
    shown = splash.show(**args, stream=_Window())
    if not written:  # the terminal took no escape sequences: everything as it was
        assert shown is None
        assert restored == [True]
        return
    assert shown is not None
    try:
        assert restored == []
        shown.close()
        assert restored == [True]
    finally:
        atexit.unregister(shown.close)
