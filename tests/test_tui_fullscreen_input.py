"""Typing in the full screen: completion, history, pastes."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from pathlib import Path

from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.input import create_pipe_input
from tests.fullscreen_kit import (
    ScreenOutput,
    eventually,
    full_screen,
    make_full_app,
    rendered_rows,
    timed,
)
from tests.scripted import Turn

from karox6.tui_app import FullScreenTui


@timed
async def test_slash_completion_menu_and_at_file_attachment(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "demo.py").write_text("ANSWER = 7\n", encoding="utf-8")

    with full_screen(tmp_path, rows=24, columns=100, workspace=ws) as (ui, keys, _out):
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


@timed
async def test_completion_menu_refreshes_after_backspace(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "demo.py").write_text("ANSWER = 7\n", encoding="utf-8")
    (ws / "other.txt").write_text("other\n", encoding="utf-8")

    with full_screen(tmp_path, rows=24, columns=100, workspace=ws, skills=False) as (
        ui,
        keys,
        _out,
    ):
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
                lambda: ui.input_buffer.text == "/b" and ui.input_buffer.complete_state is not None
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
                    ui.input_buffer.text == "/comp" and ui.input_buffer.complete_state is not None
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
                        c.text == "@other.txt" for c in ui.input_buffer.complete_state.completions
                    )
                )
            )


@timed
async def test_escape_after_delete_does_not_reopen_a_threaded_completion(tmp_path: Path) -> None:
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


@timed
async def test_multiline_paste_history_and_ctrl_r(tmp_path: Path) -> None:
    hist_path = tmp_path / "home" / "chat_history"
    with full_screen(tmp_path, workspace=tmp_path / "ws", history=hist_path) as (ui, keys, _out):
        app, provider = make_full_app(
            tmp_path, [Turn(text="r1"), Turn(text="r2"), Turn(text="r3"), Turn(text="r4")], ui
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
