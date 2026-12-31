from __future__ import annotations

import asyncio
import contextlib
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from types import TracebackType

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import DummyOutput
from tests.scripted import ScriptedProvider, Turn

from karox6 import cli, tui_app
from karox6.core import events as ev
from karox6.core.messages import Usage
from karox6.core.session import SessionConfig
from karox6.tools.base import ApprovalRequest, ToolResult
from karox6.tui import ChatApp
from karox6.tui_app import FullScreenTui


class ScreenOutput(DummyOutput):
    """DummyOutput that records alternate-screen, mouse, resize and frame text."""

    def __init__(self, rows: int = 24, columns: int = 100) -> None:
        self.size = Size(rows=rows, columns=columns)
        self.frames: list[str] = []
        self.alt_entered = 0
        self.alt_left = 0
        self.in_alt_screen = False
        self.mouse_enabled = 0
        self.mouse_disabled = 0
        self.rendered_sizes: set[Size] = set()

    def write(self, data: str) -> None:
        self.frames.append(data)

    def write_raw(self, data: str) -> None:
        self.frames.append(data)

    def enter_alternate_screen(self) -> None:
        self.alt_entered += 1
        self.in_alt_screen = True

    def quit_alternate_screen(self) -> None:
        self.alt_left += 1
        self.in_alt_screen = False

    def enable_mouse_support(self) -> None:
        self.mouse_enabled += 1

    def disable_mouse_support(self) -> None:
        self.mouse_disabled += 1

    def get_size(self) -> Size:
        return self.size

    def flush(self) -> None:
        self.rendered_sizes.add(self.size)

    @property
    def text(self) -> str:
        return "".join(self.frames)


def run_timed[T](coro: Coroutine[object, object, T], timeout: float = 15.0) -> T:
    """Run an async test body with a hard timeout so a bug fails fast instead of hanging."""
    return asyncio.run(asyncio.wait_for(coro, timeout=timeout))


async def eventually(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def send_terminal_text(keys, text: str) -> None:
    if sys.platform == "win32":
        keys.send_text(text)
        return
    fd = keys.pipe.write_fd
    os.set_blocking(fd, False)
    data = memoryview(text.encode("utf-8"))
    while data:
        try:
            written = os.write(fd, data)
        except BlockingIOError:
            written = 0
        if written:
            data = data[written:]
        else:
            await asyncio.sleep(0.001)


def rendered_rows(ui: FullScreenTui) -> list[str]:
    """Extract the currently painted lines from prompt_toolkit's rendered Screen."""
    screen = ui.app.renderer.last_rendered_screen
    if screen is None:
        return []
    rows = ui.app.output.get_size().rows
    cols = ui.app.output.get_size().columns
    out: list[str] = []
    for y in range(rows):
        row = screen.data_buffer[y]
        out.append("".join(row[x].char for x in range(cols)))
    return out


def make_full_app(
    tmp_path: Path,
    turns: list[Turn],
    ui: FullScreenTui,
    *,
    config_kwargs: dict[str, object] | None = None,
    **kwargs: object,
) -> tuple[ChatApp, ScriptedProvider]:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = SessionConfig(
        model="test-model",
        workspace=ws,
        home=tmp_path / "home",
        stream_deltas=True,
        **(config_kwargs or {}),  # type: ignore[arg-type]
    )
    provider = ScriptedProvider(list(turns))
    app = ChatApp(
        config=cfg,
        provider=provider,
        read_line=ui.read_line,
        read_answer=ui.dialogs.answer,
        read_secret=ui.dialogs.secret,
        write=ui.write,
        display_factory=ui.turn_display,
        color=True,
        **kwargs,  # type: ignore[arg-type]
    )
    ui.attach_app(app)
    return app, provider


# -- 1. alternate screen enter / leave (normal and exception) --------------------------


def test_alternate_screen_enters_and_leaves_on_exit_and_exception(tmp_path: Path) -> None:
    async def go() -> None:
        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path,
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            async with ui:
                await eventually(lambda: out.alt_entered == 1)
                assert out.in_alt_screen is True
                assert out.mouse_enabled == 1
            assert out.alt_left == 1
            assert out.in_alt_screen is False
            assert out.mouse_disabled == 1

        # Exception inside the context must also restore the terminal cleanly.
        out2 = ScreenOutput()
        with create_pipe_input() as keys2:
            ui2 = FullScreenTui(
                workspace=tmp_path,
                home=tmp_path / "home",
                input=keys2,
                output=out2,
                complete_in_thread=False,
            )

            async def enter_and_fail() -> None:
                async with ui2:
                    await eventually(lambda: out2.alt_entered == 1)
                    assert out2.in_alt_screen is True
                    raise RuntimeError("boom")

            with pytest.raises(RuntimeError, match="boom"):
                await enter_and_fail()
            assert out2.alt_left == 1
            assert out2.in_alt_screen is False
            assert out2.mouse_disabled == 1

    run_timed(go())


# -- 2. layout (welcome at top, status bar, input at bottom) + send + streaming --------


def test_layout_bottom_input_status_bar_and_streaming(tmp_path: Path) -> None:
    async def go() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        git = ws / ".git"
        git.mkdir()
        (git / "HEAD").write_text("ref: refs/heads/feat-ui\n", encoding="utf-8")

        out = ScreenOutput(rows=24, columns=100)
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=ws,
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            turn = Turn(
                text="Привет, мир! Streamed reply.",
                usage=Usage(input_tokens=800, output_tokens=200),
            )
            app, provider = make_full_app(tmp_path, [turn], ui)
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(
                    lambda: (
                        any("KaroX " in row for row in rendered_rows(ui))
                        and any("› " in row for row in rendered_rows(ui))
                    )
                )
                rows = rendered_rows(ui)
                # Welcome card at the top; at the bottom the activity line (blank between
                # turns), the input box (its top, the prompt, its lower edge with the keys)
                # and the status bar.
                assert "KaroX " in rows[0]
                assert not rows[-5].strip()
                assert rows[-4].startswith("╭─")
                assert rows[-4].rstrip().endswith("╮")
                assert rows[-3].startswith("│ › ")
                assert rows[-3].rstrip().endswith("│")
                assert rows[-2].startswith("╰")
                assert "enter send" in rows[-2]
                assert "test-model" in rows[-1]
                assert "ws (feat-ui)" in rows[-1]
                assert rows[-1].rstrip().endswith("approvals ask")

                # Send a Cyrillic message and verify streaming + status bar tokens update.
                keys.send_text("Покажи ответ\r")
                await eventually(
                    lambda: (
                        "Привет, мир! Streamed reply." in ui.transcript.plain_text
                        and "✓ completed" in ui.transcript.plain_text
                    )
                )
                assert "› Покажи ответ" in ui.transcript.plain_text
                await eventually(  # the status bar shows how long the turn took
                    lambda: (
                        ui.mode == "prompt"
                        and re.search(r" \d+\.\ds · approvals", rendered_rows(ui)[-1]) is not None
                    )
                )

                # Quit via Ctrl+D on empty prompt.
                keys.send_bytes(b"\x04")
                assert await asyncio.wait_for(running, 3) == 0
                assert provider.requests[0].messages[0].content == "Покажи ответ"
            assert out.in_alt_screen is False

    run_timed(go())


# -- 3. auto-scroll vs scrolled-up (PageUp, PageDown, mouse wheel, End, Ctrl+End) ------


def test_scroll_autoscroll_pageup_wheel_and_end_jump(tmp_path: Path) -> None:
    async def go() -> None:
        out = ScreenOutput(rows=12, columns=80)
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path,
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            async with ui:
                for i in range(60):
                    ui.write(f"line-{i:02d}\n")
                await eventually(lambda: any("line-59" in row for row in rendered_rows(ui)))
                assert ui.transcript.follow is True
                bottom_scroll = ui.transcript.scroll_top
                assert bottom_scroll > 0

                # PageUp scrolls up and disables auto-scroll.
                keys.send_bytes(b"\x1b[5~")
                await eventually(lambda: not ui.transcript.follow)
                scrolled_pos = ui.transcript.scroll_top
                assert scrolled_pos < bottom_scroll
                await eventually(lambda: "lines below (end)" in rendered_rows(ui)[-5])

                # New streamed output arrives while scrolled up: viewport stays put!
                ui.write("line-60\nline-61\nline-62\n")
                await asyncio.sleep(0.05)
                assert ui.transcript.follow is False
                assert ui.transcript.scroll_top == scrolled_pos

                # Mouse wheel scrolls up further and down.
                ui.transcript.mouse_handler(
                    MouseEvent(
                        position=Point(0, 0),
                        event_type=MouseEventType.SCROLL_UP,
                        button=MouseButton.NONE,
                        modifiers=frozenset(),
                    )
                )
                assert ui.transcript.scroll_top == max(0, scrolled_pos - 3)
                after_wheel_up = ui.transcript.scroll_top
                ui.transcript.mouse_handler(
                    MouseEvent(
                        position=Point(0, 0),
                        event_type=MouseEventType.SCROLL_DOWN,
                        button=MouseButton.NONE,
                        modifiers=frozenset(),
                    )
                )
                assert ui.transcript.scroll_top == after_wheel_up + 3

                # End jumps back to bottom and re-enables auto-scroll.
                keys.send_bytes(b"\x1b[F")
                await eventually(lambda: ui.transcript.follow)
                await eventually(lambda: any("line-62" in row for row in rendered_rows(ui)))

                # Scroll up again and test Ctrl+End jumping back to bottom.
                keys.send_bytes(b"\x1b[5~")
                await eventually(lambda: not ui.transcript.follow)
                keys.send_bytes(b"\x1b[1;5F")
                await eventually(lambda: ui.transcript.follow)

                # New output now auto-scrolls again.
                ui.write("line-63\n")
                await eventually(lambda: any("line-63" in row for row in rendered_rows(ui)))

    run_timed(go())


def test_scrollbar_drag_track_click_and_wheel_scroll_transcript(tmp_path: Path) -> None:
    async def go() -> None:
        out = ScreenOutput(rows=15, columns=80)
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            async with ui:
                await eventually(lambda: ui.layout.transcript_window.render_info is not None)
                info = ui.layout.transcript_window.render_info
                assert info is not None
                height = info.window_height
                for i in range(height * 10):
                    ui.write(f"line-{i:02d}\n")
                last = f"line-{height * 10 - 1:02d}"
                await eventually(lambda: any(last in row for row in rendered_rows(ui)))
                assert ui.transcript.scroll_top == ui.transcript.max_scroll
                assert ui.transcript.max_scroll > 0

                info = ui.layout.transcript_window.render_info
                assert info is not None
                x = info._x_offset + info.window_width  # the right-margin column
                y0 = info._y_offset
                content = info.content_height
                thumb_height = int(min(height, max(1, height * height / content)))
                thumb_top = int(height * info.vertical_scroll / content)
                assert 0 <= thumb_top < height
                assert thumb_height >= 1

                def mouse(
                    y: int,
                    kind: MouseEventType,
                    button: MouseButton = MouseButton.LEFT,
                ) -> object:
                    handler = ui.app.renderer.mouse_handlers.mouse_handlers[y0 + y][x]
                    return handler(
                        MouseEvent(
                            position=Point(x=x, y=y0 + y),
                            event_type=kind,
                            button=button,
                            modifiers=frozenset(),
                        )
                    )

                # Dragging the thumb two rows up moves the scroll position proportionally.
                mouse(thumb_top, MouseEventType.MOUSE_DOWN)
                mouse(thumb_top - 2, MouseEventType.MOUSE_MOVE)
                expected = round((thumb_top - 2) * content / height)
                assert ui.transcript.scroll_top == max(0, min(ui.transcript.max_scroll, expected))
                mouse(thumb_top - 2, MouseEventType.MOUSE_UP)

                # A click above the thumb pages up; a click below it pages down again.
                page = max(1, height - 2)
                before = ui.transcript.scroll_top
                mouse(0, MouseEventType.MOUSE_DOWN)
                assert ui.transcript.scroll_top == max(0, before - page)
                mouse(0, MouseEventType.MOUSE_UP)
                thumb_top = int(height * ui.transcript.scroll_top / content)
                assert thumb_top < height - 1
                before = ui.transcript.scroll_top
                mouse(height - 1, MouseEventType.MOUSE_DOWN)
                assert ui.transcript.scroll_top == min(ui.transcript.max_scroll, before + page)
                mouse(height - 1, MouseEventType.MOUSE_UP)

                # The wheel works over the scrollbar column too.
                before = ui.transcript.scroll_top
                mouse(0, MouseEventType.SCROLL_UP, MouseButton.NONE)
                assert ui.transcript.scroll_top == max(0, before - 3)

                # Dragging to the track's last row reaches the end rather than stopping
                # a few lines early because the one-cell thumb has less travel room.
                thumb_top = int(height * ui.transcript.scroll_top / content)
                mouse(thumb_top, MouseEventType.MOUSE_DOWN)
                mouse(height - 1, MouseEventType.MOUSE_MOVE)
                assert ui.transcript.scroll_top == ui.transcript.max_scroll
                mouse(height - 1, MouseEventType.MOUSE_UP)

    run_timed(go())


def test_scrollbar_drag_into_content_uses_the_frames_scroll_until_a_redraw(
    tmp_path: Path,
) -> None:
    async def go() -> None:
        out = ScreenOutput(rows=15, columns=80)
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            async with ui:
                await eventually(lambda: ui.layout.transcript_window.render_info is not None)
                info = ui.layout.transcript_window.render_info
                assert info is not None
                height = info.window_height
                for i in range(height * 10):
                    ui.write(f"line-{i:02d}\n")
                last = f"line-{height * 10 - 1:02d}"
                await eventually(lambda: any(last in row for row in rendered_rows(ui)))

                info = ui.layout.transcript_window.render_info
                assert info is not None
                content = info.content_height
                thumb_height = int(min(height, max(1, height * height / content)))
                travel = max(1, height - thumb_height)
                thumb_top = int(height * info.vertical_scroll / content)
                assert thumb_top >= 2
                x_content = info._x_offset
                x_scrollbar = info._x_offset + info.window_width
                y0 = info._y_offset

                def mouse_at(
                    x: int,
                    y: int,
                    kind: MouseEventType,
                    button: MouseButton = MouseButton.LEFT,
                ) -> object:
                    handler = ui.app.renderer.mouse_handlers.mouse_handlers[y0 + y][x]
                    return handler(
                        MouseEvent(
                            position=Point(x=x, y=y0 + y),
                            event_type=kind,
                            button=button,
                            modifiers=frozenset(),
                        )
                    )

                # These events are handled synchronously, so both moves reach the mouse
                # handlers of the frame at info.vertical_scroll before any redraw.
                mouse_at(x_scrollbar, thumb_top, MouseEventType.MOUSE_DOWN)
                mouse_at(x_content, thumb_top - 1, MouseEventType.MOUSE_MOVE)
                first = round((thumb_top - 1) * ui.transcript.max_scroll / travel)
                assert ui.transcript.scroll_top == first
                mouse_at(x_content, thumb_top - 2, MouseEventType.MOUSE_MOVE)
                second = round((thumb_top - 2) * ui.transcript.max_scroll / travel)
                assert ui.transcript.scroll_top == second
                mouse_at(x_content, thumb_top - 2, MouseEventType.MOUSE_UP)

    run_timed(go())


# -- 4. Esc and Ctrl+C interrupt a running turn; double Ctrl+C exits -------------------


@pytest.mark.parametrize("key", [b"\x1b", b"\x03"], ids=["escape", "ctrl-c"])
def test_esc_and_ctrl_c_interrupt_running_turn(tmp_path: Path, key: bytes) -> None:
    async def go() -> None:
        started = asyncio.Event()
        cleaned = asyncio.Event()

        class SlowTool:
            name, description, parameters, read_only = "wait", "slow tool", {}, True

            async def run(self, args: dict[str, object], ctx: object) -> ToolResult:
                started.set()
                try:
                    await asyncio.sleep(3600)
                finally:
                    await asyncio.sleep(0.02)
                    cleaned.set()
                return ToolResult("unreachable")

        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            app, _ = make_full_app(
                tmp_path,
                [Turn(calls=[("wait", {})]), Turn(text="recovered")],
                ui,
                extra_tools=[SlowTool()],
            )
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")
                keys.send_text("start slow\r")
                await asyncio.wait_for(started.wait(), 3)
                await eventually(
                    lambda: ui.mode == "running" and "Running wait" in rendered_rows(ui)[-5]
                )
                # Interrupt the turn.
                keys.send_bytes(key)
                await eventually(lambda: "! stopped" in ui.transcript.plain_text)
                assert cleaned.is_set()
                await eventually(lambda: ui.mode == "prompt")

                # Session stays alive for the next turn.
                keys.send_text("after\r")
                await eventually(lambda: "recovered" in ui.transcript.plain_text)
                await eventually(lambda: ui.mode == "prompt")

                # Ctrl+C on non-empty draft clears draft, then two empty Ctrl+C exit.
                keys.send_text("draft\x03")
                await eventually(lambda: ui.input_buffer.text == "")
                keys.send_bytes(b"\x03")
                await eventually(lambda: "Press Ctrl+C again to exit." in ui.transcript.plain_text)
                keys.send_bytes(b"\x03")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


# -- 5. completion menu on / and @file attachment --------------------------------------


def test_slash_completion_menu_and_at_file_attachment(tmp_path: Path) -> None:
    async def go() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "demo.py").write_text("ANSWER = 7\n", encoding="utf-8")

        out = ScreenOutput(rows=24, columns=100)
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=ws,
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            app, provider = make_full_app(tmp_path, [Turn(text="Got it.")], ui)
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")

                # Typing "/" opens the completion menu with descriptions above the input box.
                keys.send_text("/co")
                await eventually(
                    lambda: (
                        ui.input_buffer.complete_state is not None
                        and any("/cost" in row for row in rendered_rows(ui))
                    )
                )
                screen_text = "\n".join(rendered_rows(ui))
                assert "/cost" in screen_text
                assert "/compact" in screen_text
                assert "token" in screen_text.lower()

                # Tab selects the first completion (/cost), Enter applies it, Enter runs it.
                keys.send_text("\t\r\r")
                await eventually(lambda: "requests   0" in ui.transcript.plain_text)

                # Type an @file mention, verify completion, apply and send.
                keys.send_text("check @dem")
                await eventually(
                    lambda: (
                        (state := ui.input_buffer.complete_state) is not None
                        and any(c.text == "@demo.py" for c in state.completions)
                    )
                )
                keys.send_text("\t\r\r")
                await eventually(lambda: "Got it." in ui.transcript.plain_text)
                assert "attached: demo.py" in ui.transcript.plain_text
                assert "ANSWER = 7" in provider.requests[0].messages[0].content

                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


def test_completion_menu_refreshes_after_backspace(tmp_path: Path) -> None:
    async def go() -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "demo.py").write_text("ANSWER = 7\n", encoding="utf-8")
        (ws / "other.txt").write_text("other\n", encoding="utf-8")

        out = ScreenOutput(rows=24, columns=100)
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=ws,
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
                skills=False,
            )
            async with ui:
                await eventually(lambda: ui.app.renderer.height_is_known)

                keys.send_text("/")
                await eventually(lambda: ui.input_buffer.complete_state is not None)
                state = ui.input_buffer.complete_state
                assert state is not None
                full_count = len(state.completions)
                assert full_count > 10

                keys.send_text("b")
                await eventually(
                    lambda: (
                        ui.input_buffer.text == "/b" and ui.input_buffer.complete_state is not None
                    )
                )
                state = ui.input_buffer.complete_state
                assert state is not None
                assert [c.text for c in state.completions] == ["/bridge"]

                keys.send_text("\x7f")
                await eventually(lambda: ui.input_buffer.text == "/")
                await eventually(
                    lambda: (
                        ui.input_buffer.complete_state is not None
                        and len(ui.input_buffer.complete_state.completions) == full_count
                    )
                )

                # Deleting a longer prefix all the way back to "/" brings the full list back too.
                keys.send_text("comp")
                await eventually(
                    lambda: (
                        ui.input_buffer.text == "/comp"
                        and ui.input_buffer.complete_state is not None
                    )
                )
                keys.send_text("\x7f" * 4)
                await eventually(lambda: ui.input_buffer.text == "/")
                await eventually(
                    lambda: (
                        ui.input_buffer.complete_state is not None
                        and len(ui.input_buffer.complete_state.completions) == full_count
                    )
                )

                # @file completion follows the same rule: deleting the filter shows all files.
                keys.send_text("\x7f")  # leave the empty prompt first
                await eventually(lambda: ui.input_buffer.text == "")
                keys.send_text("check @dem")
                await eventually(
                    lambda: (
                        ui.input_buffer.complete_state is not None
                        and any(
                            c.text == "@demo.py" for c in ui.input_buffer.complete_state.completions
                        )
                    )
                )
                keys.send_text("\x7f" * 3)
                await eventually(lambda: ui.input_buffer.text == "check @")
                await eventually(
                    lambda: (
                        ui.input_buffer.complete_state is not None
                        and any(
                            c.text == "@demo.py" for c in ui.input_buffer.complete_state.completions
                        )
                        and any(
                            c.text == "@other.txt"
                            for c in ui.input_buffer.complete_state.completions
                        )
                    )
                )

    run_timed(go())


def test_escape_after_delete_does_not_reopen_a_threaded_completion(tmp_path: Path) -> None:
    class SlowCompleter(Completer):
        def __init__(self) -> None:
            self.calls: list[str] = []
            self.entered = threading.Event()
            self.release = threading.Event()

        def get_completions(
            self, document: Document, complete_event: CompleteEvent
        ) -> Iterator[Completion]:
            del complete_event
            self.calls.append(document.text)
            self.entered.set()
            yield Completion("x", start_position=0)
            self.release.wait(2)
            yield Completion("y", start_position=0)

    async def go() -> None:
        completer = SlowCompleter()
        out = ScreenOutput(rows=24, columns=100)
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                completer=completer,
                complete_in_thread=True,
                skills=False,
            )
            async with ui:
                try:
                    await eventually(lambda: ui.app.renderer.height_is_known)
                    keys.send_text("/")
                    await eventually(
                        lambda: (
                            (state := ui.input_buffer.complete_state) is not None
                            and bool(state.completions)
                        )
                    )

                    keys.send_text("\x7f")
                    await eventually(lambda: ui.input_buffer.text == "")
                    keys.send_text("\x1b")
                    await eventually(lambda: not ui.input_buffer._retry_completion_after_delete)

                    completer.release.set()
                    await eventually(lambda: not ui.input_buffer._completion_running)
                    assert completer.calls == ["/"]
                    assert ui.input_buffer.complete_state is None
                finally:
                    completer.release.set()

    run_timed(go())


# -- 6. multiline input, bracketed paste, history & Ctrl+R -----------------------------


def test_multiline_paste_history_and_ctrl_r(tmp_path: Path) -> None:
    async def go() -> None:
        hist_path = tmp_path / "home" / "chat_history"
        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                history=hist_path,
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            app, provider = make_full_app(
                tmp_path,
                [Turn(text="r1"), Turn(text="r2"), Turn(text="r3"), Turn(text="r4")],
                ui,
            )
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")

                # Alt+Enter inserts newline; Enter sends one multiline message.
                keys.send_text("first\x1b\rsecond\r")
                await eventually(lambda: "r1" in ui.transcript.plain_text)
                assert provider.requests[0].messages[0].content == "first\nsecond"

                # Ctrl+J inserts newline; Enter sends.
                keys.send_text("alpha\nbeta\r")
                await eventually(lambda: "r2" in ui.transcript.plain_text)
                assert provider.requests[1].messages[-1].content == "alpha\nbeta"

                # Bracketed paste stays a single message.
                keys.send_text("\x1b[200~p1\np2\np3\x1b[201~\r")
                await eventually(lambda: "r3" in ui.transcript.plain_text)
                assert provider.requests[2].messages[-1].content == "p1\np2\np3"

                # Ctrl+R searches history for "alpha" and re-sends it. The input line gets
                # its history back a moment after a message is sent (prompt_toolkit reloads
                # it at the next repaint, through a thread): keys sent in the same instant
                # would search an empty history.
                await eventually(lambda: ui.mode == "prompt")
                await eventually(lambda: "alpha\nbeta" in ui.input_buffer._working_lines)
                keys.send_text("\x12alpha\r\r")
                await eventually(lambda: "r4" in ui.transcript.plain_text)
                assert provider.requests[3].messages[-1].content == "alpha\nbeta"

                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


# -- 7. inline approval dialog (y / n / a / Esc) inside the full-screen app ------------


def test_approval_dialog_inside_fullscreen_app(tmp_path: Path) -> None:
    class ApprovalTool:
        name, description, parameters, read_only = "danger", "needs approval", {}, False

        async def run(self, args: dict[str, object], ctx: object) -> ToolResult:
            ok = await ctx.approve(  # type: ignore[attr-defined]
                ApprovalRequest("danger", "rm -rf build", "rm.test", "deletes files")
            )
            return ToolResult("ran" if ok else "denied by user", is_error=not ok)

    async def go() -> None:
        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            turns = [Turn(calls=[("danger", {})]), Turn(text="done")] * 4
            app, _ = make_full_app(tmp_path, turns, ui, extra_tools=[ApprovalTool()])
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")

                # Turn 1: answer 'n' -> denied.
                keys.send_text("one\r")
                await eventually(
                    lambda: (
                        ui.mode == "question"
                        and any("Approval required" in r for r in rendered_rows(ui))
                        and any("Run it?" in r for r in rendered_rows(ui))
                    )
                )
                assert out.in_alt_screen is True
                assert out.alt_entered == 1  # never left alternate screen
                keys.send_text("n\r")
                await eventually(lambda: ui.transcript.plain_text.count("✓ completed") == 1)

                # Turn 2: answer 'y' -> ran.
                keys.send_text("two\r")
                await eventually(lambda: ui.mode == "question")
                keys.send_text("y\r")
                await eventually(lambda: ui.transcript.plain_text.count("✓ completed") == 2)

                # Turn 3: answer 'a' -> always allow, status bar updates to approve:allow.
                keys.send_text("three\r")
                await eventually(lambda: ui.mode == "question")
                keys.send_text("a\r")
                await eventually(lambda: ui.transcript.plain_text.count("✓ completed") == 3)
                assert app.approval_mode == "allow"
                await eventually(lambda: "approvals allow" in rendered_rows(ui)[-1])

                # Turn 4: runs without asking.
                keys.send_text("four\r")
                await eventually(lambda: ui.transcript.plain_text.count("✓ completed") == 4)

                results = [m.content for m in app.session.messages if m.role == "tool"]
                assert results == ["denied by user", "ran", "ran", "ran"]

                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


# -- 8. /key hidden input (secret never echoed or rendered) ----------------------------


def test_key_command_hides_secret_and_never_echoes_it(tmp_path: Path) -> None:
    async def go() -> None:
        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            app, _ = make_full_app(tmp_path, [], ui)
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")
                keys.send_text("/key\r")
                await eventually(
                    lambda: (
                        ui.mode == "secret" and any("Hidden input" in r for r in rendered_rows(ui))
                    )
                )
                keys.send_text("sk-super-secret-value\r")
                await eventually(lambda: "key saved" in ui.transcript.plain_text)
                assert "sk-super-secret-value" not in ui.transcript.plain_text
                assert "sk-super-secret-value" not in out.text
                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


# -- 9. /clear clears the pane, re-shows welcome card, keeps session -------------------


def test_clear_command_clears_pane_and_keeps_session(tmp_path: Path) -> None:
    async def go() -> None:
        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            app, _ = make_full_app(tmp_path, [Turn(text="unique-old-reply")], ui)
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")
                keys.send_text("hello\r")
                await eventually(lambda: "unique-old-reply" in ui.transcript.plain_text)
                sid = app.session.session_id

                keys.send_text("/clear\r")
                await eventually(
                    lambda: (
                        "unique-old-reply" not in ui.transcript.plain_text
                        and f"session {sid} kept (2 messages)" in ui.transcript.plain_text
                    )
                )
                assert "KaroX " in ui.transcript.plain_text
                assert app.session.session_id == sid
                assert len(app.session.messages) == 2

                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


# -- 10. resize + unicode + control sequence sanitization ------------------------------


def test_resize_and_sanitization_of_model_control_sequences(tmp_path: Path) -> None:
    async def go() -> None:
        out = ScreenOutput(rows=20, columns=80)
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            app, _ = make_full_app(tmp_path, [], ui)
            async with ui:
                app.view.show(ev.TextDelta("\x1b[2J\x1b]0;pwn\x07Кириллица и 界 тест " * 10))
                app.view.show(ev.AssistantMessage(step=1, text="ignored"))
                await eventually(lambda: "Кириллица" in ui.transcript.plain_text)
                assert "\x1b[2J" not in ui.transcript.plain_text
                assert "pwn" not in ui.transcript.plain_text

                for size in (Size(rows=10, columns=24), Size(rows=24, columns=90)):
                    out.size = size
                    ui.invalidate()
                    await eventually(lambda s=size: s in out.rendered_sizes)
                assert "Кириллица" in ui.transcript.plain_text

    run_timed(go())


# -- 11. exit summary, TTY fullscreen default, --inline and non-TTY fallback -----------


def _install_cli_timeout(monkeypatch: pytest.MonkeyPatch, timeout: float = 15.0) -> None:
    orig_run_async = cli.run_async

    def timed_run_async[T](coro: Coroutine[object, object, T], *args: object) -> T:
        return orig_run_async(asyncio.wait_for(coro, timeout=timeout), *args)

    monkeypatch.setattr(cli, "run_async", timed_run_async)


def test_cli_fullscreen_default_prints_exit_summary_after_leaving_alt_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import chat_input

    ws = tmp_path / "ws"
    ws.mkdir()
    out = ScreenOutput()
    normal_stdout: list[str] = []
    alt_state_when_summary_printed: list[bool] = []

    def capture_stdout(text: str) -> None:
        alt_state_when_summary_printed.append(out.in_alt_screen)
        normal_stdout.append(text)

    provider = ScriptedProvider([Turn(text="done!")])
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(chat_input, "stdout_write", capture_stdout)
    monkeypatch.setattr(cli, "_provider", lambda _args: provider)
    _install_cli_timeout(monkeypatch)

    async def no_mcp(*_a: object, **_kw: object) -> tuple[list[object], list[object]]:
        return [], []

    monkeypatch.setattr(cli, "_mcp_tools", no_mcp)

    driver_errors: list[BaseException] = []
    with create_pipe_input() as keys, create_app_session(input=keys, output=out):
        orig_cls = tui_app.FullScreenTui
        created: list[FullScreenTui] = []

        class TestFullScreenTui(orig_cls):
            def __init__(self, *args: object, **kwargs: object) -> None:
                kwargs["complete_in_thread"] = False
                super().__init__(*args, **kwargs)  # type: ignore[arg-type]
                self._driver_task: asyncio.Task[None] | None = None
                created.append(self)

            async def __aenter__(self) -> FullScreenTui:
                res = await super().__aenter__()

                async def drive() -> None:
                    try:
                        await eventually(lambda: self.mode == "prompt")
                        keys.send_text("hello\r")
                        await eventually(lambda: "done!" in self.transcript.plain_text)
                        await eventually(lambda: self.mode == "prompt")
                        keys.send_text("/quit\r")
                    except BaseException as exc:
                        driver_errors.append(exc)
                        if self.app.is_running and not self.app.is_done:
                            self.app.exit()

                self._driver_task = asyncio.create_task(drive())
                return res

            async def __aexit__(
                self,
                exc_type: type[BaseException] | None,
                exc: BaseException | None,
                tb: TracebackType | None,
            ) -> None:
                if self._driver_task is not None:
                    if not self._driver_task.done():
                        self._driver_task.cancel()
                    with contextlib.suppress(BaseException):
                        await self._driver_task
                    self._driver_task = None
                await super().__aexit__(exc_type, exc, tb)

        monkeypatch.setattr(tui_app, "FullScreenTui", TestFullScreenTui)
        rc = cli.main(
            [
                "chat",
                "--model",
                "test-model",
                "--base-url",
                "http://127.0.0.1:1/v1",
                "--home",
                str(tmp_path / "home"),
                "--cwd",
                str(ws),
            ]
        )

    assert not driver_errors, f"driver failed: {driver_errors!r}"
    assert rc == 0
    assert len(created) == 1
    assert out.alt_entered == 1
    assert out.alt_left == 1
    assert out.in_alt_screen is False
    # Exit summary was written AFTER leaving the alternate screen.
    assert alt_state_when_summary_printed == [False]
    summary = "".join(normal_stdout)
    assert "karox chat --resume " in summary
    assert "Session " in summary


def test_cli_inline_flag_forces_inline_mode_even_on_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import chat_input

    ws = tmp_path / "ws"
    ws.mkdir()
    captured: list[str] = []
    lines = iter(("/help", "/quit"))

    async def read(prompt: str) -> str:
        captured.append(prompt)
        return next(lines)

    def fail_fullscreen(*_a: object, **_kw: object) -> None:
        pytest.fail("FullScreenTui must not be instantiated with --inline")

    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(tui_app, "FullScreenTui", fail_fullscreen)
    monkeypatch.setattr(chat_input, "terminal_io", lambda _h, **_kw: (read, read))
    monkeypatch.setattr(chat_input, "stdout_write", captured.append)
    _install_cli_timeout(monkeypatch)

    rc = cli.main(
        [
            "chat",
            "--inline",
            "--model",
            "test-model",
            "--home",
            str(tmp_path / "home"),
            "--cwd",
            str(ws),
        ]
    )
    assert rc == 0
    assert any("KaroX " in chunk for chunk in captured)


def test_cli_non_tty_falls_back_to_inline_without_fullscreen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import chat_input

    ws = tmp_path / "ws"
    ws.mkdir()
    captured: list[str] = []
    lines = iter(("/quit",))

    async def read(prompt: str) -> str:
        return next(lines)

    def fail_fullscreen(*_a: object, **_kw: object) -> None:
        pytest.fail("FullScreenTui must not be instantiated when stdin/stdout are not TTYs")

    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "missing.toml"))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(tui_app, "FullScreenTui", fail_fullscreen)
    monkeypatch.setattr(chat_input, "terminal_io", lambda _h, **_kw: (read, read))
    monkeypatch.setattr(chat_input, "stdout_write", captured.append)
    _install_cli_timeout(monkeypatch)

    rc = cli.main(
        [
            "chat",
            "--model",
            "test-model",
            "--home",
            str(tmp_path / "home"),
            "--cwd",
            str(ws),
        ]
    )
    assert rc == 0
    assert any("KaroX " in chunk for chunk in captured)


# -- 12. mouse drag selection: highlight on the drag, plain text on the clipboard ------


def _mouse(x: int, y: int, kind: MouseEventType, button: MouseButton) -> MouseEvent:
    return MouseEvent(
        position=Point(x=x, y=y), event_type=kind, button=button, modifiers=frozenset()
    )


def test_drag_selects_text_highlights_and_release_copies_plain_text(tmp_path: Path) -> None:
    async def go() -> None:
        copied: list[str] = []
        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
                copy_to_clipboard=lambda text: copied.append(text) or "fake",
            )
            async with ui:
                ui.write("first line here\n╭─ frame ─╮\nsecond line there\n")
                await eventually(lambda: any("second line" in r for r in rendered_rows(ui)))
                t = ui.transcript
                t.mouse_handler(_mouse(1, 0, MouseEventType.MOUSE_DOWN, MouseButton.LEFT))
                t.mouse_handler(_mouse(5, 2, MouseEventType.MOUSE_MOVE, MouseButton.LEFT))
                ui.invalidate()
                await asyncio.sleep(0.1)
                screen = ui.app.renderer.last_rendered_screen
                assert screen is not None
                selected = {
                    (y, x)
                    for y in range(3)
                    for x in range(10)
                    if "class:selected" in screen.data_buffer[y][x].style
                }
                assert (0, 1) in selected
                assert (2, 4) in selected
                assert (0, 0) not in selected
                t.mouse_handler(_mouse(5, 2, MouseEventType.MOUSE_UP, MouseButton.LEFT))
                await eventually(lambda: copied)
                # plain text; box characters in the text are text (only what the chat
                # itself marked as decoration is left out), wraps of one line stay joined
                assert copied == ["irst line here\n╭─ frame ─╮\nsecon"]
                await eventually(lambda: any("copied 32 chars" in r for r in rendered_rows(ui)))

    run_timed(go())


def test_selection_stays_anchored_to_content_when_scrolled_or_streaming(
    tmp_path: Path,
) -> None:
    async def go() -> None:
        copied: list[str] = []
        out = ScreenOutput(rows=10, columns=40)
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
                copy_to_clipboard=lambda text: copied.append(text) or "fake",
            )
            async with ui:
                for i in range(30):
                    ui.write(f"line-{i:02d} some words\n")
                await eventually(lambda: ui.transcript.total_visual_lines > 10)
                t = ui.transcript
                t.scroll_page_up()  # a selection names content rows, scrolled or not
                assert not t.follow
                t.mouse_handler(_mouse(0, 3, MouseEventType.MOUSE_DOWN, MouseButton.LEFT))
                t.mouse_handler(_mouse(6, 4, MouseEventType.MOUSE_MOVE, MouseButton.LEFT))
                t.mouse_handler(_mouse(6, 4, MouseEventType.MOUSE_UP, MouseButton.LEFT))
                await eventually(lambda: copied)
                # content row 3 is "line-03" wherever the viewport stands
                assert copied == ["line-03 some words\nline-0"]
                ui.write("fresh output while selected\n")
                t.mouse_handler(_mouse(0, 3, MouseEventType.MOUSE_DOWN, MouseButton.LEFT))
                t.mouse_handler(_mouse(6, 4, MouseEventType.MOUSE_MOVE, MouseButton.LEFT))
                t.mouse_handler(_mouse(6, 4, MouseEventType.MOUSE_UP, MouseButton.LEFT))
                await eventually(lambda: len(copied) == 2)
                assert copied[1] == copied[0]  # streaming did not shift the selection

    run_timed(go())


# -- 13. long paste: compact placeholder, full text sent, big-paste warning ------------


def test_a_long_paste_shows_one_placeholder_and_sends_everything(tmp_path: Path) -> None:
    async def go() -> None:
        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            data = "\n".join(f"pasted row {i} with some text" for i in range(5000))
            app, provider = make_full_app(tmp_path, [Turn(text="got it")], ui)
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")

                t0 = time.perf_counter()
                await send_terminal_text(keys, "see this \x1b[200~" + data + "\x1b[201~")
                await eventually(
                    lambda: ui.input_buffer.text.startswith("see this [pasted 5,000 lines")
                )
                assert time.perf_counter() - t0 < 0.3  # paste-to-responsive, this PC
                shown = ui.input_buffer.text
                assert shown == "see this [pasted 5,000 lines · 150 KB]"
                assert len(chat_requests(provider)) == 0  # a paste never sends itself

                keys.send_text(" attached\r")
                await eventually(lambda: "got it" in ui.transcript.plain_text)
                sent = provider.requests[0].messages[-1].content
                assert sent == f"see this {data} attached"
                assert "[pasted 5,000 lines" in ui.transcript.plain_text  # compact echo

                # The placeholder is just text: typing around it and deleting works.
                await send_terminal_text(keys, "\x1b[200~" + data + "\x1b[201~")
                await eventually(lambda: "[pasted" in ui.input_buffer.text)
                buf = ui.input_buffer
                buf.cursor_position = len(buf.text)
                buf.delete_before_cursor(len(buf.text))
                assert buf.text == ""
                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


def chat_requests(provider: ScriptedProvider) -> list[object]:
    return provider.requests


def test_a_paste_over_two_mb_asks_before_it_sends(tmp_path: Path) -> None:
    async def go() -> None:
        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            data = "top line\n" + ("x" * (2 * 1024 * 1024 + 100))
            # a huge model window keeps the ~600k-token message below the compaction
            # threshold, so the only request is the chat call itself
            app, provider = make_full_app(
                tmp_path,
                [Turn(text="read all")],
                ui,
                config_kwargs={"context_window": 4_000_000, "context_limit": 4_000_000},
            )
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")
                await send_terminal_text(keys, "\x1b[200~" + data + "\x1b[201~")
                # the parser collects the whole 2 MB before the placeholder shows
                await eventually(lambda: "[pasted" in ui.input_buffer.text, timeout=10)
                keys.send_text("\r")
                await eventually(lambda: "2.0 MB" in ui.transcript.plain_text)
                assert provider.requests == []  # warned, not sent
                keys.send_text("\r")
                await eventually(lambda: "read all" in ui.transcript.plain_text)
                assert provider.requests[0].messages[-1].content == data
                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


# -- 14. Ctrl+V: text into the input, a picture onto the message ------------------------


def test_ctrl_v_pastes_clipboard_text_and_an_image_only_clipboard_attaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import clipboard

    clip: dict[str, object] = {"text": "clipboard text here", "image": False}
    monkeypatch.setattr(clipboard, "grab_text", lambda: clip["text"])  # type: ignore[return-value]
    monkeypatch.setattr(
        clipboard,
        "grab_image",
        lambda target: _png(target) if clip["image"] else _no_picture(),
    )

    async def go() -> None:
        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            app, provider = make_full_app(tmp_path, [Turn(text="nice"), Turn(text="a cat")], ui)
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")

                # Text on the clipboard pastes into the input like any paste.
                keys.send_text("\x16")  # Ctrl+V
                await eventually(lambda: ui.input_buffer.text == "clipboard text here")
                keys.send_text("\r")
                await eventually(lambda: "nice" in ui.transcript.plain_text)
                assert provider.requests[0].messages[-1].content == "clipboard text here"

                # An image-only clipboard (no text) attaches a picture instead.
                clip["text"], clip["image"] = None, True
                keys.send_text("\x16")
                await eventually(lambda: "[picture 1:" in ui.transcript.plain_text)
                await eventually(lambda: any("[picture 1:" in r for r in rendered_rows(ui)))
                keys.send_text("what is it?\r")
                await eventually(lambda: "a cat" in ui.transcript.plain_text)
                assert len(provider.requests[1].messages[-1].images) == 1

                # A Windows Terminal sends an empty bracketed paste for the same.
                monkeypatch.setattr("karox6.tui_keys._windows_terminal", lambda: True)
                keys.send_text("\x1b[200~\x1b[201~")
                await eventually(lambda: len(app.images.pending) == 1)
                await eventually(
                    lambda: ui.transcript.plain_text.count("goes with your next message") == 2
                )
                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


def _no_picture() -> Path:
    from karox6 import clipboard

    raise clipboard.ClipboardError("the clipboard holds no picture")


def _png(path: Path) -> Path:
    from karox6.tools.screen import encode_png

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode_png(4, 3, bytes([10, 200, 30]) * 12))
    return path


# -- 15. /copy on the full screen: the answer lands on the clipboard -------------------


def test_copy_command_writes_the_answer_through_the_clipboard_fn(tmp_path: Path) -> None:
    async def go() -> None:
        copied: list[str] = []
        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
                copy_to_clipboard=lambda text: copied.append(text) or "fake",
            )
            app, _ = make_full_app(
                tmp_path,
                [Turn(text="the answer")],
                ui,
                copy_to_clipboard=lambda text: copied.append(text) or "fake",
            )
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")
                keys.send_text("hi\r")
                await eventually(lambda: "the answer" in ui.transcript.plain_text)
                keys.send_text("/copy\r")
                await eventually(lambda: "copied 10 chars (answer)" in ui.transcript.plain_text)
                assert copied == ["the answer"]
                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


# -- typing ahead while a turn runs: Alt+Enter, and pictures stay with their message --


def test_type_ahead_keeps_alt_enter_and_each_message_its_own_pictures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import clipboard

    monkeypatch.setattr(clipboard, "grab_text", lambda: None)
    monkeypatch.setattr(clipboard, "grab_image", _png)

    async def go() -> None:
        started, release = asyncio.Event(), asyncio.Event()

        class GatedTool:
            name, description, parameters, read_only = "wait", "gated tool", {}, True

            async def run(self, args: dict[str, object], ctx: object) -> ToolResult:
                started.set()
                await release.wait()
                return ToolResult("released")

        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            app, provider = make_full_app(
                tmp_path,
                [
                    Turn(calls=[("wait", {})]),
                    Turn(text="turn one over"),
                    Turn(text="answer A"),
                    Turn(text="answer B"),
                ],
                ui,
                extra_tools=[GatedTool()],
            )
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")
                keys.send_text("go\r")
                await asyncio.wait_for(started.wait(), 3)
                await eventually(lambda: ui.mode == "running")

                # Alt+Enter (Escape + Enter in one read) is a newline, not a stop.
                keys.send_text("first\x1b\rline")
                await eventually(lambda: ui.input_buffer.text == "first\nline")
                assert ui.mode == "running"
                assert "! stopped" not in ui.transcript.plain_text

                # A picture, then the message is queued: the picture goes with it.
                keys.send_text("\x16")
                await eventually(lambda: len(app.images.pending) == 1)
                keys.send_text("\r")
                await eventually(lambda: not app.images.pending)
                # The next draft gets its own picture and is not sent yet.
                keys.send_text("\x1bv")  # Alt+V while running attaches too
                await eventually(lambda: len(app.images.pending) == 1)
                keys.send_text("second")

                release.set()
                await eventually(lambda: "answer A" in ui.transcript.plain_text)
                first = provider.requests[2].messages[-1]
                assert "first\nline" in str(first.content)
                assert len(first.images) == 1
                assert len(app.images.pending) == 1  # still waiting with "second"
                keys.send_text("\r")
                await eventually(lambda: "answer B" in ui.transcript.plain_text)
                assert len(provider.requests[3].messages[-1].images) == 1

                # Ctrl+C clears the draft and the pictures whose chips sat in it.
                await eventually(lambda: ui.mode == "prompt")
                keys.send_text("\x16")
                await eventually(lambda: len(app.images.pending) == 1)
                keys.send_text("third\x03")
                await eventually(lambda: not app.images.pending)
                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


def test_commands_that_only_look_or_set_answer_while_the_turn_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import clipboard

    monkeypatch.setattr(clipboard, "grab_text", lambda: None)
    monkeypatch.setattr(clipboard, "grab_image", _png)

    async def go() -> None:
        started, release = asyncio.Event(), asyncio.Event()

        class GatedTool:
            name, description, parameters, read_only = "wait", "gated tool", {}, True

            async def run(self, args: dict[str, object], ctx: object) -> ToolResult:
                started.set()
                await release.wait()
                return ToolResult("released")

        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=ScreenOutput(),
                complete_in_thread=False,
            )
            replies = [Turn(calls=[("wait", {})]), Turn(text="turn over"), Turn(text="bye")]
            app, provider = make_full_app(tmp_path, replies, ui, extra_tools=[GatedTool()])
            text = ui.transcript
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")
                keys.send_text("go\r")
                await asyncio.wait_for(started.wait(), 3)
                await eventually(lambda: ui.mode == "running")

                def send(line: str) -> None:
                    ui.input_buffer.text = line
                    ui.draft.submit(None)

                # A picture waiting for the next message is not the command's.
                keys.send_text("\x16")
                await eventually(lambda: len(app.images.pending) == 1)
                send("/effort")
                await eventually(lambda: "reasoning effort: provider default" in text.plain_text)
                assert "/effort" in text.plain_text
                assert len(app.images.pending) == 1
                send("/effort high")
                await eventually(lambda: "reasoning effort: high" in text.plain_text)
                send("/status")
                await eventually(lambda: "workspace  " in text.plain_text)
                send("/cost")
                await eventually(lambda: "requests   1" in text.plain_text)
                assert ui.mode == "running"
                assert not ui._queued_inputs
                assert "turn over" not in text.plain_text

                # What would change the session under the turn waits, as before.
                send("/new")
                await asyncio.sleep(0.05)
                assert len(ui._queued_inputs) == 1
                assert "new session" not in text.plain_text

                # Esc on an open command menu closes the menu, not the turn.
                keys.send_text("/sta")
                await eventually(lambda: ui.input_buffer.complete_state is not None)
                keys.send_text("\x1b")
                await eventually(lambda: ui.input_buffer.complete_state is None)
                assert ui.mode == "running"
                assert ui.input_buffer.text == "/sta"
                ui.input_buffer.reset()

                release.set()
                await eventually(lambda: "new session" in text.plain_text)
                assert "stopped" not in text.plain_text
                assert text.plain_text.index("turn over") < text.plain_text.index("new session")
                # the running turn's next request already had the new level
                assert [r.reasoning_effort for r in provider.requests] == [None, "high"]
                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


def test_two_quick_enters_and_a_queued_paste_keep_pictures_with_the_right_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import clipboard

    monkeypatch.setattr(clipboard, "grab_text", lambda: None)
    monkeypatch.setattr(clipboard, "grab_image", _png)

    async def go() -> None:
        started, release = asyncio.Event(), asyncio.Event()

        class GatedTool:
            name, description, parameters, read_only = "wait", "gated tool", {}, True

            async def run(self, args: dict[str, object], ctx: object) -> ToolResult:
                started.set()
                await release.wait()
                return ToolResult("released")

        out = ScreenOutput()
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=out,
                complete_in_thread=False,
            )
            replies = [Turn(text="a"), Turn(text="b"), Turn(calls=[("wait", {})])]
            replies += [Turn(text="waited"), Turn(text="c"), Turn(text="d")]
            app, provider = make_full_app(tmp_path, replies, ui, extra_tools=[GatedTool()])
            async with ui:
                running = asyncio.create_task(app.run())
                await eventually(lambda: ui.mode == "prompt")
                keys.send_text("\x16")
                await eventually(lambda: len(app.images.pending) == 1)
                # Two Enters before the chat loop has taken the first line (two reads;
                # in one read the second is a pasted line end).
                for line in ("A", "B"):
                    ui.input_buffer.text = line
                    ui.draft.submit(None)
                await eventually(lambda: len(provider.requests) == 2 and ui.mode == "prompt")
                assert len(provider.requests[0].messages[-1].images) == 1
                assert provider.requests[1].messages[-1].images == []

                # /paste queued during a turn: its picture goes with the next message
                keys.send_text("go\r")
                await asyncio.wait_for(started.wait(), 3)
                await eventually(lambda: ui.mode == "running")
                for line in ("/paste", "what is it?"):
                    ui.input_buffer.text = line
                    ui.draft.submit(None)
                assert len(ui._queued_inputs) == 2
                ui.draft.insert_paste("\n".join(f"pasted {n}" for n in range(40)))
                ui.draft.submit(None)
                release.set()
                await eventually(lambda: "\nd" in ui.transcript.plain_text)
                assert "pasted 39" in str(provider.requests[-1].messages[-1].content)
                assert "pasted 39" not in ui.transcript.plain_text  # its placeholder is
                assert "[pasted 40 lines" in ui.transcript.plain_text
                asked = provider.requests[-2].messages[-1]
                assert "what is it?" in str(asked.content)
                assert len(asked.images) == 1
                keys.send_text("/quit\r")
                assert await asyncio.wait_for(running, 3) == 0

    run_timed(go())


def test_a_question_waits_for_a_pause_in_typing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "data" typed as the question came up: its last letter and Enter were "always"."""
    monkeypatch.setattr("karox6.tui_dialogs.TYPING_PAUSE_S", 0.4)

    async def go() -> None:
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path,
                home=tmp_path / "home",
                input=keys,
                output=ScreenOutput(),
                complete_in_thread=False,
            )
            async with ui:
                ui._set_mode("running")
                ui._input_buffer.insert_text("dat")
                asked = asyncio.create_task(ui.dialogs.answer("Run it? "))
                await asyncio.sleep(0.1)
                assert ui._mode == "running"
                ui._input_buffer.insert_text("a")
                while ui._mode != "question":
                    await asyncio.sleep(0.02)
                assert ui._input_buffer.text == "data"
                asked.cancel()

    run_timed(go())
