"""Messages, commands and questions while a turn runs in the full screen."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from prompt_toolkit.input import create_pipe_input
from tests.fullscreen_kit import ScreenOutput, eventually, full_screen, make_full_app, png, timed
from tests.scripted import Turn

from karox6.tools.base import ToolResult
from karox6.tui_app import FullScreenTui


@timed
async def test_type_ahead_keeps_alt_enter_and_each_message_its_own_pictures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import clipboard

    monkeypatch.setattr(clipboard, "grab_text", lambda: None)
    monkeypatch.setattr(clipboard, "grab_image", png)

    started, release = asyncio.Event(), asyncio.Event()

    class GatedTool:
        name, description, parameters, read_only = "wait", "gated tool", {}, True

        async def run(self, args: dict[str, object], ctx: object) -> ToolResult:
            started.set()
            await release.wait()
            return ToolResult("released")

    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, _out):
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


@timed
async def test_commands_that_only_look_or_set_answer_while_the_turn_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import clipboard

    monkeypatch.setattr(clipboard, "grab_text", lambda: None)
    monkeypatch.setattr(clipboard, "grab_image", png)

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


@timed
async def test_two_quick_enters_and_a_queued_paste_keep_pictures_with_the_right_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karox6 import clipboard

    monkeypatch.setattr(clipboard, "grab_text", lambda: None)
    monkeypatch.setattr(clipboard, "grab_image", png)

    started, release = asyncio.Event(), asyncio.Event()

    class GatedTool:
        name, description, parameters, read_only = "wait", "gated tool", {}, True

        async def run(self, args: dict[str, object], ctx: object) -> ToolResult:
            started.set()
            await release.wait()
            return ToolResult("released")

    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, _out):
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


@timed
async def test_a_question_waits_for_a_pause_in_typing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "data" typed as the question came up: its last letter and Enter were "always"."""
    monkeypatch.setattr("karox6.tui_dialogs.TYPING_PAUSE_S", 0.4)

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
