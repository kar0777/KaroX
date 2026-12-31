"""Mouse interaction with the transcript scrollbar."""

from prompt_toolkit.data_structures import Point
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

from karox6.tui_transcript import _TranscriptControl


def mouse(
    y: int,
    kind: MouseEventType,
    button: MouseButton = MouseButton.LEFT,
) -> MouseEvent:
    return MouseEvent(
        position=Point(x=0, y=y), event_type=kind, button=button, modifiers=frozenset()
    )


def transcript(width: int = 20, height: int = 10, lines: int = 100) -> _TranscriptControl:
    control = _TranscriptControl()
    control.append("".join(f"line {n}\n" for n in range(lines)))
    control.create_content(width, height)
    control.scroll_to_top()
    control.create_content(width, height)  # the rendered frame starts at scroll row zero
    return control


def test_a_click_below_a_one_row_thumb_pages_instead_of_grabbing_it() -> None:
    control = transcript()
    assert control._scrollbar_thumb(10) == (0, 1)

    assert control._scrollbar_mouse(mouse(1, MouseEventType.MOUSE_DOWN), 1, 10) is None
    assert control.scroll_top == 8  # one page: height - 2
    assert control._scrollbar_drag_anchor is not None
    assert control._scrollbar_mouse(mouse(1, MouseEventType.MOUSE_UP), 1, 10) is None


def test_two_content_moves_before_a_redraw_use_the_frame_they_were_translated_for() -> None:
    control = transcript()
    control._scrollbar_mouse(mouse(0, MouseEventType.MOUSE_DOWN), 0, 10)

    # The frame that owns these mouse coordinates had scroll_top == 0. The first move
    # changes scroll_top at once; the second arrives before prompt_toolkit can redraw.
    control.mouse_handler(mouse(9, MouseEventType.MOUSE_MOVE))
    assert control.scroll_top == control.max_scroll == 90
    control.mouse_handler(mouse(8, MouseEventType.MOUSE_MOVE))
    assert control.scroll_top == 80
    control.mouse_handler(mouse(8, MouseEventType.MOUSE_UP))


def test_hover_ends_a_scrollbar_drag_but_unknown_button_motion_still_drags() -> None:
    control = transcript()
    control._scrollbar_mouse(mouse(0, MouseEventType.MOUSE_DOWN, MouseButton.UNKNOWN), 0, 10)
    control._scrollbar_mouse(mouse(5, MouseEventType.MOUSE_MOVE, MouseButton.UNKNOWN), 5, 10)
    assert control.scroll_top == 50

    control._scrollbar_mouse(mouse(0, MouseEventType.MOUSE_MOVE, MouseButton.NONE), 0, 10)
    assert control.scroll_top == 50  # hover is not a lost-drag continuation
    assert control._scrollbar_drag_offset is None
    assert control._scrollbar_drag_anchor is None
    assert control._scrollbar_mouse(mouse(9, MouseEventType.MOUSE_MOVE), 9, 10) is NotImplemented
    assert control.scroll_top == 50


def test_resize_and_content_reflow_end_a_scrollbar_drag() -> None:
    control = transcript()
    control._scrollbar_mouse(mouse(0, MouseEventType.MOUSE_DOWN), 0, 10)
    control.create_content(20, 5)  # height-only resize: no re-wrap, another track length
    assert control._scrollbar_drag_offset is None
    assert control._scrollbar_drag_anchor is None
    assert control._scrollbar_mouse(mouse(4, MouseEventType.MOUSE_MOVE), 4, 5) is NotImplemented

    control._scrollbar_mouse(mouse(0, MouseEventType.MOUSE_DOWN), 0, 5)
    control.create_content(10, 5)  # narrower width: the text re-wraps
    assert control._scrollbar_drag_offset is None
    assert control._scrollbar_drag_anchor is None

    control.append_block("folded\n", "full one\nfull two\nfull three\n")
    control.create_content(10, 5)
    control._scrollbar_mouse(mouse(0, MouseEventType.MOUSE_DOWN), 0, 5)
    control.toggle_blocks()  # folded/full blocks reflow the same width too
    assert control._scrollbar_drag_offset is None
    assert control._scrollbar_drag_anchor is None


def test_a_one_row_scrollbar_track_accepts_a_drag_without_division_errors() -> None:
    control = transcript(height=1)
    assert control._scrollbar_thumb(1) == (0, 1)
    assert control._scrollbar_mouse(mouse(0, MouseEventType.MOUSE_DOWN), 0, 1) is None
    assert control._scrollbar_mouse(mouse(0, MouseEventType.MOUSE_MOVE), 0, 1) is None
    assert control._scrollbar_mouse(mouse(0, MouseEventType.MOUSE_UP), 0, 1) is None
    assert control.scroll_top == 0
