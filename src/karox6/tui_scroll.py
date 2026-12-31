"""How far the conversation is scrolled, and its scrollbar under the mouse."""

from __future__ import annotations

from typing import TYPE_CHECKING, override

from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.layout.margins import ScrollbarMargin
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

if TYPE_CHECKING:
    from prompt_toolkit.key_binding.key_bindings import NotImplementedOrNone
    from prompt_toolkit.layout.containers import WindowRenderInfo

_WHEEL = {MouseEventType.SCROLL_UP: -3, MouseEventType.SCROLL_DOWN: 3}  # lines


class Scroll:
    """The first row in view. ``follow``: the view stays at the end while text arrives."""

    def __init__(self) -> None:
        self.follow = True
        self.top = 0
        self.total = 1  # rows of the whole conversation
        self.height = 20  # rows in view
        # Rows between the pointer and the scrollbar thumb's top while its drag lasts.
        # A track drag instead remembers the pressed row and resulting scroll position,
        # so the click pages once and subsequent movement is relative (no jump).
        self.drag_offset: float | None = None
        self.drag_anchor: tuple[float, int] | None = None

    @property
    def max(self) -> int:
        return max(0, self.total - self.height)

    @property
    def below(self) -> int:
        return max(0, self.max - self.top)

    def by(self, delta: int) -> bool:
        end = self.max
        target = max(0, min(end, self.top + delta))
        if delta < 0 and target < end:
            self.follow = False
        elif target >= end:
            self.follow = True
        changed = target != self.top
        self.top = target
        return changed

    def page_up(self) -> bool:
        return self.by(-max(1, self.height - 2))

    def page_down(self) -> bool:
        return self.by(max(1, self.height - 2))

    def to_bottom(self) -> bool:
        changed = self.top != self.max or not self.follow
        self.follow = True
        self.top = self.max
        return changed

    def to_top(self) -> bool:
        changed = self.top != 0
        self.follow = False
        self.top = 0
        return changed

    def settle(self, total: int) -> None:
        """The conversation has ``total`` rows now."""
        self.total = total
        self.top = self.max if self.follow else max(0, min(self.top, self.max))

    # -- the mouse -----------------------------------------------------------------------

    def wheel(self, event: MouseEvent) -> bool:
        """Whether the event was a turn of the wheel (and is done)."""
        delta = _WHEEL.get(event.event_type)
        if delta is not None:
            self.by(delta)
        return delta is not None

    def end_drag(self) -> None:
        self.drag_offset = self.drag_anchor = None

    def thumb(self, height: int) -> tuple[int, int] | None:
        """The thumb's first row and height in a track ``height`` rows tall, using the
        same proportions as ``ScrollbarMargin`` renders them; nothing when all fits."""
        content = self.total
        if height <= 0 or content <= height:
            return None
        thumb_height = int(min(height, max(1, height * height / content)))
        thumb_top = int(height * self.top / content)
        return thumb_top, thumb_height

    def bar_mouse(self, event: MouseEvent, row: float, height: int) -> NotImplementedOrNone:
        """A mouse event in the scrollbar's column, or anywhere while its thumb is dragged.
        ``row`` counts from the top of the view."""
        if self.wheel(event):
            return None
        kind = event.event_type
        held = event.button in (MouseButton.LEFT, MouseButton.UNKNOWN)
        thumb = self.thumb(height)
        row = max(0.0, min(height - 1.0, row))
        if kind == MouseEventType.MOUSE_DOWN:
            if not held or thumb is None:
                return NotImplemented
            self._press(row, thumb)
            return None
        if self.drag_offset is None:
            return NotImplemented
        if kind == MouseEventType.MOUSE_MOVE and held and thumb is not None:
            self._drag(row, self.drag_offset, max(1, height - thumb[1]))
        else:  # released, also where the terminal told nobody
            self.end_drag()
        return None

    def _press(self, row: float, thumb: tuple[int, int]) -> None:
        top, thumb_height = thumb
        if top <= row < top + thumb_height:
            self.drag_offset = row - top
            self.drag_anchor = None
            return
        if row < top:
            self.page_up()
        else:
            self.page_down()
        self.drag_offset = 0.0
        self.drag_anchor = (row, self.top)

    def _drag(self, row: float, offset: float, travel: int) -> None:
        if self.drag_anchor is not None:
            pressed, start = self.drag_anchor
            target = start + round((row - pressed) * self.max / travel)
        else:
            target = round(max(0.0, min(float(travel), row - offset)) * self.max / travel)
        self.by(target - self.top)


class QuietScrollbar(ScrollbarMargin):
    """The scrollbar only when there is something to scroll: a full-height bar beside a
    conversation that fits its window says nothing. Its column stays reserved, so the
    text does not re-wrap when the bar appears."""

    @override
    def create_margin(
        self, window_render_info: WindowRenderInfo, width: int, height: int
    ) -> StyleAndTextTuples:
        if window_render_info.content_height <= window_render_info.window_height:
            return []
        return super().create_margin(window_render_info, width, height)
