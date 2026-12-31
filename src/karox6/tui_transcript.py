"""The conversation on the screen: its text, how far it is scrolled, what is selected."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, override

from prompt_toolkit.data_structures import Point
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.layout import Window
from prompt_toolkit.layout.controls import UIContent, UIControl
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

from karox6.chat_input import CLEAR_SCREEN
from karox6.tui_lines import WrappedText
from karox6.tui_runs import FILL
from karox6.tui_scroll import QuietScrollbar, Scroll
from karox6.tui_selection import Selection, mark_selection
from karox6.tui_text import cell_width

if TYPE_CHECKING:
    from prompt_toolkit.key_binding.key_bindings import NotImplementedOrNone
    from prompt_toolkit.layout.mouse_handlers import MouseHandlers
    from prompt_toolkit.layout.screen import Screen, WritePosition


class TranscriptControl(UIControl):
    def __init__(self) -> None:
        self.text = WrappedText()
        self.scroll = Scroll()
        self.selection = Selection(self.text)
        self.on_copy: Callable[[str], None] | None = None  # gets the selected plain text
        self._width = 80
        self._drawn_top = 0  # the first row of the frame on the screen

    @property
    def plain_text(self) -> str:
        """All currently stored logical text (without ANSI escapes), for diagnostics/tests."""
        return "\n".join("".join(text for _, text in line) for line in self.text.lines)

    def clear(self) -> None:
        self.text = WrappedText(expanded=self.text.expanded)
        self.scroll.follow, self.scroll.top, self.scroll.total = True, 0, 1
        self._rows_moved()

    def append(self, text: str) -> None:
        if CLEAR_SCREEN in text:
            text = text.rpartition(CLEAR_SCREEN)[2]
            self.clear()
        if text:
            before = self.text.trimmed
            self.text.append(text)
            self._dropped(self.text.trimmed - before)

    def append_block(self, folded: str, full: str) -> None:
        """Lines that Ctrl+O switches between ``folded`` and ``full``."""
        before = self.text.trimmed
        self.text.append_block(folded, full)
        self._dropped(self.text.trimmed - before)

    def toggle_blocks(self) -> bool:
        """Show every block's other form; True when anything on screen changed."""
        changed = self.text.toggle_blocks()
        if changed:
            self._rows_moved()
        return changed

    def _dropped(self, lines: int) -> None:
        """The oldest ``lines`` are gone."""
        if lines:
            self._rows_moved()
            if not self.scroll.follow:
                self.scroll.top = max(0, self.scroll.top - lines)

    def _rows_moved(self) -> None:
        """Row numbers mean other text now: nothing that remembers one stays valid."""
        self.selection = Selection(self.text)
        self.scroll.end_drag()

    def _wrap(self, width: int) -> None:
        text, scroll = self.text, self.scroll
        place = None
        if text.width not in (0, width):
            self._rows_moved()
            if not scroll.follow:
                # Scrolled up: keep the text at the top of the view there, not the row
                # number (which after re-wrapping is somewhere else entirely).
                place = text.place(scroll.top)
        text.sync(width)
        row = text.row_at(place) if place is not None else None
        if row is not None:
            scroll.top = row

    @override
    def is_focusable(self) -> bool:
        return False

    @override
    def create_content(self, width: int, height: int) -> UIContent:
        width, height = max(1, width), max(1, height)
        if (width, height) != (self._width, self.scroll.height):
            self.scroll.end_drag()
        self._width, self.scroll.height = width, height
        self._wrap(width)
        text = self.text
        self.scroll.settle(text.total)
        self._drawn_top = self.scroll.top
        rows, live = text.rows, text.live_rows
        known = len(rows)
        span = self.selection.span()

        def get_line(i: int) -> StyleAndTextTuples:
            line = rows[i] if i < known else live[i - known]
            if span is not None and span[0] <= i <= span[2]:
                return mark_selection(line, i, span)
            if line and FILL in line[-1][0]:  # a tinted line runs to the edge
                used = sum(cell_width(fragment[1]) for fragment in line)
                if used < width:
                    return [*line, (line[-1][0], " " * (width - used))]
            return line

        return UIContent(
            get_line=get_line,
            line_count=text.total,
            cursor_position=Point(x=0, y=min(self.scroll.top, text.total - 1)),
            show_cursor=False,
        )

    @override
    def mouse_handler(self, mouse_event: MouseEvent) -> NotImplementedOrNone:
        if self.scroll.wheel(mouse_event):
            return None
        kind, position = mouse_event.event_type, mouse_event.position
        if kind == MouseEventType.MOUSE_DOWN:
            # Terminals can lose a release outside the transcript. A new press ends any
            # stale scrollbar drag instead of letting it capture the next selection.
            self.scroll.end_drag()
            if mouse_event.button not in (MouseButton.LEFT, MouseButton.UNKNOWN):
                return NotImplemented
            self.selection.start((position.y, position.x))
            return None
        if self.scroll.drag_offset is not None:
            # The pointer may leave the scrollbar column during a drag. In the content
            # it arrives as a document row of the frame that translated it; the visible
            # row is that minus the scroll position fixed in that frame.
            return self.scroll.bar_mouse(
                mouse_event, position.y - self._drawn_top, self.scroll.height
            )
        if not self.selection.started:
            return NotImplemented
        if kind == MouseEventType.MOUSE_MOVE and mouse_event.button == MouseButton.LEFT:
            self.selection.move((position.y, position.x))
            return None  # repaint with the highlight
        if kind == MouseEventType.MOUSE_UP:
            text = self.selection.release()
            if text and self.on_copy is not None:
                self.on_copy(text)
            return None
        return NotImplemented


class TranscriptWindow(Window):
    """The conversation window, with mouse events registered for its scrollbar margin.

    prompt_toolkit's ``Window`` only puts mouse handlers over the content rectangle;
    the margin column it paints afterwards has none. After the normal render, cover each
    scrollbar margin's rectangle too and translate its rows into viewport rows for the
    transcript control (the control itself receives document rows, not viewport rows).
    """

    @override
    def _write_to_screen_at_index(
        self,
        screen: Screen,
        mouse_handlers: MouseHandlers,
        write_position: WritePosition,
        parent_style: str,
        erase_bg: bool,
    ) -> None:
        super()._write_to_screen_at_index(
            screen, mouse_handlers, write_position, parent_style, erase_bg
        )
        control = self.content
        if not isinstance(control, TranscriptControl):
            return
        widths = [self._get_margin_width(margin) for margin in self.right_margins]
        move_x = write_position.width - sum(widths)
        for margin, width in zip(self.right_margins, widths, strict=True):
            if width > 0 and isinstance(margin, QuietScrollbar):
                x_min = write_position.xpos + move_x
                y_min = write_position.ypos
                height = write_position.height

                def scrollbar_mouse(
                    mouse_event: MouseEvent, *, _y_min: int = y_min, _height: int = height
                ) -> NotImplementedOrNone:
                    return control.scroll.bar_mouse(
                        mouse_event, mouse_event.position.y - _y_min, _height
                    )

                mouse_handlers.set_mouse_handler_for_range(
                    x_min=x_min,
                    x_max=x_min + width,
                    y_min=y_min,
                    y_max=y_min + height,
                    handler=scrollbar_mouse,
                )
            move_x += width
