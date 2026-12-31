"""The full screen: start and exit, scrolling, stopping a turn, dialogs."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from prompt_toolkit.data_structures import Size
from tests.fullscreen_kit import eventually, full_screen, make_full_app, rendered_rows, timed
from tests.scripted import Turn

from karox6.core import events as ev
from karox6.core.messages import Usage
from karox6.tools.base import ApprovalRequest, ToolResult


@timed
async def test_alternate_screen_enters_and_leaves_on_exit_and_exception(tmp_path: Path) -> None:
    with full_screen(tmp_path) as (ui, _keys, out):
        async with ui:
            await eventually(lambda: out.alt_entered == 1)
            assert out.in_alt_screen is True
            assert out.mouse_enabled == 1
        assert out.alt_left == 1
        assert out.in_alt_screen is False
        assert out.mouse_disabled == 1

    # Exception inside the context must also restore the terminal cleanly.
    with full_screen(tmp_path) as (ui2, _keys2, out2):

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


@timed
async def test_layout_bottom_input_status_bar_and_streaming(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    git = ws / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/feat-ui\n", encoding="utf-8")

    with full_screen(tmp_path, rows=24, columns=100, workspace=ws) as (ui, keys, out):
        turn = Turn(
            text="Привет, мир! Streamed reply.", usage=Usage(input_tokens=800, output_tokens=200)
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


@pytest.mark.parametrize("key", [b"\x1b", b"\x03"], ids=["escape", "ctrl-c"])
@timed
async def test_esc_and_ctrl_c_interrupt_running_turn(tmp_path: Path, key: bytes) -> None:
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

    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, _out):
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


@timed
async def test_approval_dialog_inside_fullscreen_app(tmp_path: Path) -> None:
    class ApprovalTool:
        name, description, parameters, read_only = "danger", "needs approval", {}, False

        async def run(self, args: dict[str, object], ctx: object) -> ToolResult:
            ok = await ctx.approve(  # type: ignore[attr-defined]
                ApprovalRequest("danger", "rm -rf build", "rm.test", "deletes files")
            )
            return ToolResult("ran" if ok else "denied by user", is_error=not ok)

    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, out):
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


@timed
async def test_key_command_hides_secret_and_never_echoes_it(tmp_path: Path) -> None:
    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, out):
        app, _ = make_full_app(tmp_path, [], ui)
        async with ui:
            running = asyncio.create_task(app.run())
            await eventually(lambda: ui.mode == "prompt")
            keys.send_text("/key\r")
            await eventually(
                lambda: ui.mode == "secret" and any("Hidden input" in r for r in rendered_rows(ui))
            )
            keys.send_text("sk-super-secret-value\r")
            await eventually(lambda: "key saved" in ui.transcript.plain_text)
            assert "sk-super-secret-value" not in ui.transcript.plain_text
            assert "sk-super-secret-value" not in out.text
            keys.send_text("/quit\r")
            assert await asyncio.wait_for(running, 3) == 0


@timed
async def test_clear_command_clears_pane_and_keeps_session(tmp_path: Path) -> None:
    with full_screen(tmp_path, workspace=tmp_path / "ws") as (ui, keys, _out):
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


@timed
async def test_resize_and_sanitization_of_model_control_sequences(tmp_path: Path) -> None:
    with full_screen(tmp_path, rows=20, columns=80, workspace=tmp_path / "ws") as (ui, _keys, out):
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
