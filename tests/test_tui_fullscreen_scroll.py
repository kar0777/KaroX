"""Scrolling in the full screen."""

from __future__ import annotations

import asyncio
from pathlib import Path

from prompt_toolkit.data_structures import Point
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from tests.fullscreen_kit import eventually, full_screen, rendered_rows, timed


@timed
async def test_scroll_autoscroll_pageup_wheel_and_end_jump(tmp_path: Path) -> None:
    with full_screen(tmp_path, rows=12, columns=80) as (ui, keys, _out):
        async with ui:
            for i in range(60):
                ui.write(f"line-{i:02d}\n")
            await eventually(lambda: any("line-59" in row for row in rendered_rows(ui)))
            assert ui.transcript.scroll.follow is True
            bottom_scroll = ui.transcript.scroll.top
            assert bottom_scroll > 0

            # PageUp scrolls up and disables auto-scroll.
            keys.send_bytes(b"\x1b[5~")
            await eventually(lambda: not ui.transcript.scroll.follow)
            scrolled_pos = ui.transcript.scroll.top
            assert scrolled_pos < bottom_scroll
            await eventually(lambda: "lines below (end)" in rendered_rows(ui)[-5])

            # New streamed output arrives while scrolled up: viewport stays put!
            ui.write("line-60\nline-61\nline-62\n")
            await asyncio.sleep(0.05)
            assert ui.transcript.scroll.follow is False
            assert ui.transcript.scroll.top == scrolled_pos

            # Mouse wheel scrolls up further and down.
            ui.transcript.mouse_handler(
                MouseEvent(
                    position=Point(0, 0),
                    event_type=MouseEventType.SCROLL_UP,
                    button=MouseButton.NONE,
                    modifiers=frozenset(),
                )
            )
            assert ui.transcript.scroll.top == max(0, scrolled_pos - 3)
            after_wheel_up = ui.transcript.scroll.top
            ui.transcript.mouse_handler(
                MouseEvent(
                    position=Point(0, 0),
                    event_type=MouseEventType.SCROLL_DOWN,
                    button=MouseButton.NONE,
                    modifiers=frozenset(),
                )
            )
            assert ui.transcript.scroll.top == after_wheel_up + 3

            # End jumps back to bottom and re-enables auto-scroll.
            keys.send_bytes(b"\x1b[F")
            await eventually(lambda: ui.transcript.scroll.follow)
            await eventually(lambda: any("line-62" in row for row in rendered_rows(ui)))

            # Scroll up again and test Ctrl+End jumping back to bottom.
            keys.send_bytes(b"\x1b[5~")
            await eventually(lambda: not ui.transcript.scroll.follow)
            keys.send_bytes(b"\x1b[1;5F")
            await eventually(lambda: ui.transcript.scroll.follow)

            # New output now auto-scrolls again.
            ui.write("line-63\n")
            await eventually(lambda: any("line-63" in row for row in rendered_rows(ui)))


@timed
async def test_scrollbar_drag_track_click_and_wheel_scroll_transcript(tmp_path: Path) -> None:
    with full_screen(tmp_path, rows=15, columns=80, workspace=tmp_path / "ws") as (ui, _keys, _out):
        async with ui:
            await eventually(lambda: ui.layout.transcript_window.render_info is not None)
            info = ui.layout.transcript_window.render_info
            assert info is not None
            height = info.window_height
            for i in range(height * 10):
                ui.write(f"line-{i:02d}\n")
            last = f"line-{height * 10 - 1:02d}"
            await eventually(lambda: any(last in row for row in rendered_rows(ui)))
            assert ui.transcript.scroll.top == ui.transcript.scroll.max
            assert ui.transcript.scroll.max > 0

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
                y: int, kind: MouseEventType, button: MouseButton = MouseButton.LEFT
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
            assert ui.transcript.scroll.top == max(0, min(ui.transcript.scroll.max, expected))
            mouse(thumb_top - 2, MouseEventType.MOUSE_UP)

            # A click above the thumb pages up; a click below it pages down again.
            page = max(1, height - 2)
            before = ui.transcript.scroll.top
            mouse(0, MouseEventType.MOUSE_DOWN)
            assert ui.transcript.scroll.top == max(0, before - page)
            mouse(0, MouseEventType.MOUSE_UP)
            thumb_top = int(height * ui.transcript.scroll.top / content)
            assert thumb_top < height - 1
            before = ui.transcript.scroll.top
            mouse(height - 1, MouseEventType.MOUSE_DOWN)
            assert ui.transcript.scroll.top == min(ui.transcript.scroll.max, before + page)
            mouse(height - 1, MouseEventType.MOUSE_UP)

            # The wheel works over the scrollbar column too.
            before = ui.transcript.scroll.top
            mouse(0, MouseEventType.SCROLL_UP, MouseButton.NONE)
            assert ui.transcript.scroll.top == max(0, before - 3)

            # Dragging to the track's last row reaches the end rather than stopping
            # a few lines early because the one-cell thumb has less travel room.
            thumb_top = int(height * ui.transcript.scroll.top / content)
            mouse(thumb_top, MouseEventType.MOUSE_DOWN)
            mouse(height - 1, MouseEventType.MOUSE_MOVE)
            assert ui.transcript.scroll.top == ui.transcript.scroll.max
            mouse(height - 1, MouseEventType.MOUSE_UP)


@timed
async def test_scrollbar_drag_into_content_uses_the_frames_scroll_until_a_redraw(
    tmp_path: Path,
) -> None:
    with full_screen(tmp_path, rows=15, columns=80, workspace=tmp_path / "ws") as (ui, _keys, _out):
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
                x: int, y: int, kind: MouseEventType, button: MouseButton = MouseButton.LEFT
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
            first = round((thumb_top - 1) * ui.transcript.scroll.max / travel)
            assert ui.transcript.scroll.top == first
            mouse_at(x_content, thumb_top - 2, MouseEventType.MOUSE_MOVE)
            second = round((thumb_top - 2) * ui.transcript.scroll.max / travel)
            assert ui.transcript.scroll.top == second
            mouse_at(x_content, thumb_top - 2, MouseEventType.MOUSE_UP)
