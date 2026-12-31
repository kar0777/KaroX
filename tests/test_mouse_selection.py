"""Text chosen with the mouse."""

from __future__ import annotations

from pathlib import Path

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.mouse_events import MouseButton, MouseEventType
from tests.fullscreen_kit import ScreenOutput, eventually, mouse, timed

from karox6.tui_app import FullScreenTui
from karox6.tui_selection import mark_selection
from karox6.tui_text import Palette
from karox6.tui_transcript import TranscriptControl


def _drag(
    t: TranscriptControl, start: tuple[int, int], end: tuple[int, int], width: int = 40
) -> list[str]:
    """Press at (row, character), drag, release: what the pane copies. The mouse names
    the character it is over, a spot past the end of a row names the last one."""
    got: list[str] = []
    t.on_copy = got.append
    t.create_content(width, 10)
    t.mouse_handler(mouse(start[1], start[0], MouseEventType.MOUSE_DOWN, MouseButton.LEFT))
    t.mouse_handler(mouse(end[1], end[0], MouseEventType.MOUSE_MOVE, MouseButton.LEFT))
    t.mouse_handler(mouse(end[1], end[0], MouseEventType.MOUSE_UP, MouseButton.LEFT))
    return got


def test_a_drag_to_the_end_of_a_row_takes_the_last_character_wide_or_not() -> None:
    t = TranscriptControl()
    t.append("A界\nplain row\n")
    assert _drag(t, (0, 0), (0, 1)) == ["A界"]  # 界 fills two cells, one character
    assert _drag(t, (1, 0), (1, 11)) == ["plain row"]
    assert _drag(t, (1, 0), (1, 4)) == ["plai"]  # inside a row the end is exclusive


def test_a_selection_keeps_real_spaces_and_box_characters() -> None:
    t = TranscriptControl()
    t.append("a │ b ─ c  \nnext\n")
    assert _drag(t, (0, 0), (1, 2)) == ["a │ b ─ c  \nne"]
    t = TranscriptControl()
    t.append("x  \n\n  y\n")
    assert _drag(t, (0, 0), (2, 2)) == ["x  \n\n  y"]


def test_copying_wrapped_rows_restores_the_whitespace_at_their_breaks() -> None:
    t = TranscriptControl()
    t.append("hello brave world\n")
    assert _drag(t, (0, 0), (2, 99), width=10) == ["hello brave world"]

    t = TranscriptControl()
    t.append("- alpha beta\n")
    assert _drag(t, (0, 0), (1, 99), width=10) == ["- alpha beta"]

    t = TranscriptControl()
    t.append("alpha  beta gamma\n")
    assert _drag(t, (0, 0), (2, 99), width=8) == ["alpha  beta gamma"]


def test_copying_a_wrapped_long_word_adds_no_invented_separator() -> None:
    t = TranscriptControl()
    t.append("/alpha/beta/gamma\n")
    assert _drag(t, (0, 0), (2, 99), width=8) == ["/alpha/beta/gamma"]


def test_only_what_the_chat_marked_as_decoration_is_left_out_of_a_copy() -> None:
    paint = Palette(True)
    paint.mark_frames = True
    t = TranscriptControl()
    t.append(paint.frame("│ ") + "quoted │ text\n" + paint.frame("─" * 5) + "\nbox │ ─ kept\n")
    assert "\ue001" not in t.plain_text  # the marks are consumed, never shown
    assert _drag(t, (0, 0), (2, 11)) == ["quoted │ text\n\nbox │ ─ kept"]
    plain = Palette(True)  # a chat that does not run the full screen marks nothing
    assert plain.frame("│ ") == plain("subtle", "│ ")


def test_the_highlight_of_a_row_made_of_several_fragments_is_bounded() -> None:
    sel = (0, 0, 0, 1)  # the first character only
    line = [("red", "ab"), ("blue", "cdef")]
    marked = mark_selection(line, 0, sel)
    assert "".join(text for _, text in marked) == "abcdef"
    assert [(s, t) for s, t in marked if "selected" in s] == [("red class:selected", "a")]
    far = mark_selection(line, 0, (0, 5, 0, 6))  # the last character only
    assert [t for s, t in far if "selected" in s] == ["f"]
    assert "".join(text for _, text in far) == "abcdef"


def test_a_selection_is_copied_as_it_was_when_the_drag_began_not_as_it_streams() -> None:
    t = TranscriptControl()
    t.create_content(40, 10)
    t.text.set_live("**foo")  # the streaming line, before its closing marks arrive
    t.create_content(40, 10)
    row = len(t.text.rows)
    got: list[str] = []
    t.on_copy = got.append
    t.mouse_handler(mouse(2, row, MouseEventType.MOUSE_DOWN, MouseButton.LEFT))
    t.text.set_live("\x1b[1mfoo\x1b[0m")  # the line re-formats under the mouse: "**" is gone
    t.create_content(40, 10)
    t.mouse_handler(mouse(4, row, MouseEventType.MOUSE_MOVE, MouseButton.LEFT))
    t.mouse_handler(mouse(4, row, MouseEventType.MOUSE_UP, MouseButton.LEFT))
    assert got == ["foo"]


def test_a_new_wrap_width_drops_a_selection_whose_rows_changed_meaning() -> None:
    t = TranscriptControl()
    t.append("some text here\n")
    t.create_content(40, 10)
    t.mouse_handler(mouse(0, 0, MouseEventType.MOUSE_DOWN, MouseButton.LEFT))
    t.mouse_handler(mouse(5, 0, MouseEventType.MOUSE_MOVE, MouseButton.LEFT))
    assert t.selection.plain() == "some "
    t.create_content(10, 10)
    assert t.selection.plain() == ""


def test_a_real_mouse_drag_to_the_blank_right_of_a_wide_row_copies_all_of_it(
    tmp_path: Path,
) -> None:
    """Through prompt_toolkit's own mouse handling, which names the last character for
    any spot past the end of a row."""
    copied: list[str] = []

    async def go() -> None:
        with create_pipe_input() as keys:
            ui = FullScreenTui(
                workspace=tmp_path / "ws",
                home=tmp_path / "home",
                input=keys,
                output=ScreenOutput(),
                complete_in_thread=False,
                copy_to_clipboard=lambda text: copied.append(text) or "fake",
            )
            async with ui:
                ui.write("A界\n")
                await eventually(lambda: any("A界" in r for r in _rows(ui)))
                row = next(i for i, r in enumerate(_rows(ui)) if "A界" in r)
                y = row + 1  # terminal coordinates count from 1
                keys.send_text(f"\x1b[<0;1;{y}M\x1b[<32;30;{y}M\x1b[<0;30;{y}m")
                await eventually(lambda: bool(copied))

    timed(go)()
    assert copied == ["A界"]


def _rows(ui: FullScreenTui) -> list[str]:
    from tests.fullscreen_kit import rendered_rows

    return rendered_rows(ui)
