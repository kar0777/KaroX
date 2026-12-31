"""Pastes and clipboard reads while a message is being written."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest
from prompt_toolkit.input import create_pipe_input
from tests.fullscreen_kit import ScreenOutput, eventually, make_full_app, timed
from tests.scripted import Turn

from karox6 import clipboard, tui_input
from karox6.tui_app import FullScreenTui


class SlowClipboard:
    """A ``grab_text`` that waits for the test to let it go."""

    def __init__(self, *texts: str | None) -> None:
        self.texts = list(texts)
        self.gate = threading.Event()
        self.calls = 0

    def __call__(self) -> str | None:
        self.calls += 1
        self.gate.wait(10)
        return self.texts.pop(0)


def _ui(tmp_path: Path, keys: object, out: ScreenOutput | None = None) -> FullScreenTui:
    return FullScreenTui(
        workspace=tmp_path / "ws",
        home=tmp_path / "home",
        input=keys,  # type: ignore[arg-type]
        output=out or ScreenOutput(),
        complete_in_thread=False,
    )


@timed
async def test_typing_around_a_paste_stays_in_order(tmp_path: Path) -> None:
    with create_pipe_input() as keys:
        ui = _ui(tmp_path, keys)
        app, provider = make_full_app(tmp_path, [Turn(text="one"), Turn(text="two")], ui)
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("A\x1b[200~B\x1b[201~C\r")
            await eventually(lambda: len(provider.requests) == 1)
            assert provider.requests[0].messages[-1].content == "ABC"
            await eventually(lambda: ui.mode == "prompt")
            big = "\n".join(f"row {i}" for i in range(50))
            keys.send_text("A\x1b[200~" + big + "\x1b[201~C\r")
            await eventually(lambda: len(provider.requests) == 2)
            assert provider.requests[1].messages[-1].content == f"A{big}C"
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("/quit\r")
            assert await asyncio.wait_for(running, 3) == 0


@timed
async def test_a_paste_split_in_the_middle_of_a_crlf_has_one_line_end(tmp_path: Path) -> None:
    with create_pipe_input() as keys:
        ui = _ui(tmp_path, keys)
        async with ui:
            await asyncio.sleep(0.05)
            keys.send_text("\x1b[200~line\r\x1b[201~\x1b[200~\n\ttext\x1b[201~")
            await eventually(lambda: "text" in ui.input_buffer.text)
            assert ui.input_buffer.text == "line\n\ttext"


@timed
async def test_ctrl_c_drops_the_pastes_of_the_cancelled_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A merged paste still waiting, a clipboard read still running, a placeholder:
    none of them survives into the next draft."""
    monkeypatch.setattr(tui_input, "_windows_console", lambda: True)
    slow = SlowClipboard("late clipboard text")
    monkeypatch.setattr(clipboard, "grab_text", slow)

    with create_pipe_input() as keys:
        ui = _ui(tmp_path, keys)
        app, provider = make_full_app(tmp_path, [Turn(text="ok")], ui)
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("A" + "x" * 40 + "\x03")  # a burst, then Ctrl+C
            await eventually(lambda: ui.input_buffer.text == "")
            await asyncio.sleep(0.4)  # longer than the paste's hold
            assert ui.input_buffer.text == ""
            keys.send_text("B\x16")  # a slow Ctrl+V ...
            await eventually(lambda: slow.calls == 1)
            keys.send_text("\x03")  # ... and Ctrl+C before it answers
            await eventually(lambda: ui.input_buffer.text == "")
            slow.gate.set()
            await asyncio.sleep(0.3)
            assert ui.input_buffer.text == ""
            # a placeholder typed by hand after Ctrl+C is only text
            big = "\n".join(f"row {i}" for i in range(50))
            keys.send_text("\x1b[200~" + big + "\x1b[201~")
            await eventually(lambda: "[pasted" in ui.input_buffer.text)
            label = ui.input_buffer.text
            keys.send_text("\x03")
            await eventually(lambda: ui.input_buffer.text == "")
            keys.send_text(label + "\r")
            await eventually(lambda: len(provider.requests) == 1)
            assert provider.requests[0].messages[-1].content == label
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("/quit\r")
            assert await asyncio.wait_for(running, 3) == 0


@timed
async def test_enter_waits_for_a_running_clipboard_read_and_two_ctrl_v_both_land(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = SlowClipboard("[one]", "[two]")
    monkeypatch.setattr(clipboard, "grab_text", slow)

    with create_pipe_input() as keys:
        ui = _ui(tmp_path, keys)
        app, provider = make_full_app(tmp_path, [Turn(text="ok")], ui)
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("A\x16\x16C\r")  # A, two Ctrl+V, C, Enter
            await eventually(lambda: slow.calls == 1)
            await asyncio.sleep(0.3)
            assert provider.requests == []  # the Enter is waiting for the clipboard
            assert ui.input_buffer.text == "AC"
            slow.gate.set()
            await eventually(lambda: len(provider.requests) == 1)
            # both texts, in order, where the keys were pressed
            assert provider.requests[0].messages[-1].content == "A[one][two]C"
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("/quit\r")
            assert await asyncio.wait_for(running, 3) == 0


@timed
async def test_a_pasted_label_of_an_earlier_paste_stays_as_pasted(tmp_path: Path) -> None:
    with create_pipe_input() as keys:
        ui = _ui(tmp_path, keys)
        app, provider = make_full_app(tmp_path, [Turn(text="ok")], ui)
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            first = "\n".join(f"first {i}" for i in range(30))
            keys.send_text("\x1b[200~" + first + "\x1b[201~")
            await eventually(lambda: "[pasted" in ui.input_buffer.text)
            label = ui.input_buffer.text
            second = "\n".join(f"second {i}" for i in range(1000)) + f"\nsee {label}"
            keys.send_text("\x1b[200~" + second + "\x1b[201~")
            await eventually(lambda: ui.input_buffer.text.count("[pasted") == 2)
            keys.send_text("\r")
            await eventually(lambda: len(provider.requests) == 1)
            assert provider.requests[0].messages[-1].content == first + second
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("/quit\r")
            assert await asyncio.wait_for(running, 3) == 0


@timed
async def test_an_empty_bracketed_paste_reads_the_clipboard_only_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow = SlowClipboard("never read")
    slow.gate.set()
    monkeypatch.setattr(clipboard, "grab_text", slow)
    monkeypatch.setattr("karox6.tui_keys._windows_terminal", lambda: False)

    with create_pipe_input() as keys:
        ui = _ui(tmp_path, keys)
        app, _ = make_full_app(tmp_path, [], ui)
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("\x1b[200~\x1b[201~")
            await asyncio.sleep(0.4)
            assert slow.calls == 0
            assert ui.input_buffer.text == ""
            keys.send_text("/quit\r")
            assert await asyncio.wait_for(running, 3) == 0


def test_leaving_does_not_wait_for_a_clipboard_thread_that_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    seen: list[str] = []

    def blocked() -> None:
        seen.append("reading")
        gate.wait(6)

    monkeypatch.setattr(clipboard, "grab_text", blocked)

    async def go() -> None:
        with create_pipe_input() as keys:
            ui = _ui(tmp_path, keys)
            app, _ = make_full_app(tmp_path, [], ui)
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")
                keys.send_text("\x16")
                await eventually(lambda: bool(seen))
                keys.send_text("\x04")  # Ctrl+D on an empty line leaves
                assert await asyncio.wait_for(running, 3) == 0

    started = time.monotonic()
    try:
        timed(go)()
        assert time.monotonic() - started < 3.0  # asyncio.run did not wait for the thread
    finally:
        gate.set()


def test_osc52_goes_out_from_the_event_loop_and_no_copy_loses_its_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()

    def fake_copy(text: str, *, emit_osc52: object = None) -> str:
        if text == "slow":
            gate.wait(5)
        emit_osc52(clipboard.osc52(text))  # type: ignore[operator]
        return "osc52"

    monkeypatch.setattr(clipboard, "copy_text", fake_copy)
    writers: list[int] = []

    class ThreadedOutput(ScreenOutput):
        def write_raw(self, data: str) -> None:
            if data.startswith("\x1b]52"):
                writers.append(threading.get_ident())
            super().write_raw(data)

    async def go() -> None:
        out = ThreadedOutput()
        with create_pipe_input() as keys:
            ui = _ui(tmp_path, keys, out)
            async with ui:
                ui.copying.selection("slow")
                await asyncio.sleep(0.05)
                ui.copying.selection("fast")
                await eventually(lambda: clipboard.osc52("fast") in out.text)
                gate.set()
                await eventually(lambda: clipboard.osc52("slow") in out.text)
                assert set(writers) == {threading.get_ident()}

    try:
        timed(go)()
    finally:
        gate.set()
