"""The conversation on the screen: its lines, scrolling, the mouse."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple, cast, override

from prompt_toolkit.data_structures import Point
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.layout import (
    Window,
)
from prompt_toolkit.layout.controls import UIContent, UIControl
from prompt_toolkit.layout.margins import ScrollbarMargin
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

from karox6.chat_input import CLEAR_SCREEN
from karox6.tui_runs import (
    DECO,
    FILL,
    Run,
    _continuation_for,
    _expand_tabs,
    _parse_lines,
    _runs,
    _runs_style_key,
    _slice_runs,
    _StyleKey,
    _wrap_complete_detailed,
    _WrapResult,
)
from karox6.tui_text import (
    cell_width,
)
from karox6.tui_wrap import (
    WordWrapper,
    extend,
)

if TYPE_CHECKING:
    from prompt_toolkit.key_binding.key_bindings import NotImplementedOrNone
    from prompt_toolkit.layout.containers import WindowRenderInfo
    from prompt_toolkit.layout.mouse_handlers import MouseHandlers
    from prompt_toolkit.layout.screen import Screen, WritePosition

MAX_LOGICAL_LINES = 20_000
_TRIM_BATCH = 2_000
_WHEEL = {MouseEventType.SCROLL_UP: -3, MouseEventType.SCROLL_DOWN: 3}  # lines


class _TranscriptControl(UIControl):
    """Scrollable, incrementally wrapped conversation pane.

    A logical line is a list of styled runs. Text that streams into the last line is
    wrapped where the previous piece ended, so a long paragraph costs its new characters
    per frame, not its whole length (a 30,000-character paragraph took 11 s of CPU before).
    """

    def __init__(self) -> None:
        self._lines: list[list[Run]] = [[]]
        self._chars: int = 0  # cells in the open (last) line, for tab stops
        self._wrap_width: int = 0
        self._wrapped_cache: list[list[StyleAndTextTuples]] = []
        self._line_cache: list[dict[int, _WrapResult]] = [{}]
        self._visual_offsets: list[int] = []
        self._visual_lines: list[StyleAndTextTuples] = [[]]
        self._visual_joins: list[str] = [""]
        self._dirty_from: int = 0
        # The open line's incremental word wrapper: (logical line index, runs fed, state).
        self._open_wrap: tuple[int, int, WordWrapper] | None = None

        # Tool output that Ctrl+O shows or folds: [first line, line count, folded, full].
        self._blocks: list[list[Any]] = []
        self._trimmed = 0  # lines dropped from the top so far
        self.expanded: bool = False
        self._live: list[Run] = []  # the answer's line still being streamed
        self._live_lines: list[StyleAndTextTuples] = []
        self._live_joins: list[str] = []
        # The live line's append-only wrapper: (width, text fed, style key, state).
        self._live_wrap: tuple[int, str, _StyleKey, WordWrapper] | None = None

        self.follow: bool = True
        self.scroll_top: int = 0
        self._rendered_scroll_top: int = 0
        self.last_width: int = 80
        self.last_height: int = 20
        self.total_visual_lines: int = 1

        # Mouse drag selection: anchor and current point as (visual row, character
        # column) of the content on screen. ``on_copy`` gets the selected plain text.
        self._sel_anchor: tuple[int, int] | None = None
        self._sel_point: tuple[int, int] | None = None
        # The rows as they were when the button went down: text that streams in (and a
        # markdown line that re-formats when its closing mark arrives) must not move
        # under a selection being dragged.
        self._frozen: _RowsView | None = None
        self.on_copy: Callable[[str], None] | None = None
        # Rows between the pointer and the scrollbar thumb's top while its drag lasts.
        # A track drag instead remembers the pressed row and resulting scroll position,
        # so the click pages once and subsequent movement is relative (no jump).
        self._scrollbar_drag_offset: float | None = None
        self._scrollbar_drag_anchor: tuple[float, int] | None = None

    def _reset_selection(self) -> None:
        self._sel_anchor = self._sel_point = None
        self._frozen = None

    def _reset_scrollbar_drag(self) -> None:
        self._scrollbar_drag_offset = None
        self._scrollbar_drag_anchor = None

    @property
    def max_scroll(self) -> int:
        return max(0, self.total_visual_lines - self.last_height)

    @property
    def lines_below(self) -> int:
        return max(0, self.max_scroll - self.scroll_top)

    @property
    def plain_text(self) -> str:
        """All currently stored logical text (without ANSI escapes), for diagnostics/tests."""
        return "\n".join("".join(text for _, text in line) for line in self._lines)

    def clear(self) -> None:
        self._lines = [[]]
        self._chars = 0
        self._wrapped_cache = []
        self._line_cache = [{}]
        self._visual_offsets = []
        self._visual_lines = [[]]
        self._visual_joins = [""]
        self._dirty_from = 0
        self._open_wrap = None
        self._blocks = []
        self._live = []
        self._live_joins = []
        self._live_wrap = None
        self.follow = True
        self.scroll_top = 0
        self.total_visual_lines = 1
        self._reset_selection()
        self._reset_scrollbar_drag()

    def set_live(self, text: str) -> None:
        """Show ``text`` (one line, may hold colours) after the last line until replaced."""
        self._live = _runs(text.replace("\n", " ")) if text else []
        if not text:
            self._live_wrap = None

    def append_block(self, folded: str, full: str) -> None:
        """Lines that Ctrl+O switches between ``folded`` and ``full`` (each ends in a
        newline)."""
        if self._lines[-1]:
            self.append("\n")
        start = self._trimmed + len(self._lines) - 1
        self.append(full if self.expanded else folded)
        if self._lines[-1]:
            self.append("\n")
        start -= self._trimmed  # adding the block may have dropped old lines
        if start >= 0:
            self._blocks.append([start, len(self._lines) - 1 - start, folded, full])

    def toggle_blocks(self) -> bool:
        """Show every block's other form; True when anything on screen changed."""
        self.expanded = not self.expanded
        if not self._blocks:
            return False
        shift = 0
        for block in self._blocks:
            block[0] += shift
            start, count, folded, full = block
            lines = _parse_lines(full if self.expanded else folded)
            self._lines[start : start + count] = lines
            shift += len(lines) - count
            block[1] = len(lines)
        self._dirty_from = min(self._dirty_from, self._blocks[0][0])
        self._open_wrap = None
        self._line_cache = [{} for _ in self._lines]
        self._reset_selection()  # line numbers moved
        self._reset_scrollbar_drag()
        return True

    def append(self, text: str) -> None:
        if not text:
            return
        if CLEAR_SCREEN in text:
            _, _, text = text.rpartition(CLEAR_SCREEN)
            self.clear()
            if not text:
                return
        text = text.replace("\r\n", "\n").replace("\r", "")
        open_index = len(self._lines) - 1
        for style, chunk in _runs(text):
            for n, raw in enumerate(chunk.split("\n")):
                if n:
                    self._lines.append([])
                    self._line_cache.append({})
                    self._chars = 0
                if raw:
                    self._line_cache[-1].clear()
                    part = _expand_tabs(raw, self._chars) if "\t" in raw else raw
                    self._lines[-1].append((style, part))
                    self._chars += cell_width(part)
        self._dirty_from = min(self._dirty_from, open_index)
        if len(self._lines) > MAX_LOGICAL_LINES:
            drop = _TRIM_BATCH
            self._trimmed += drop
            del self._lines[:drop]
            del self._line_cache[:drop]
            self._forget_wraps()
            for block in self._blocks:
                block[0] -= drop
            self._blocks = [block for block in self._blocks if block[0] >= 0]
            self._reset_selection()  # line numbers moved
            self._reset_scrollbar_drag()
            if not self.follow:
                self.scroll_top = max(0, self.scroll_top - drop)

    def _forget_wraps(self) -> None:
        """The rows on the screen are worked out again, from the first line."""
        self._wrapped_cache = []
        self._visual_offsets = []
        self._visual_lines = []
        self._visual_joins = []
        self._dirty_from = 0
        self._open_wrap = None

    def _displayed_logical_count(self) -> int:
        if len(self._lines) > 1 and not self._lines[-1]:
            return len(self._lines) - 1
        return len(self._lines)

    def _wrap_complete_cached(self, index: int, width: int) -> _WrapResult:
        """The immutable logical line's wrap at ``width``, kept for later resizes."""
        cache = self._line_cache[index]
        found = cache.get(width)
        if found is not None:
            cache[width] = cache.pop(width)  # most recently used
            return found
        if len(cache) >= 2:
            cache.pop(next(iter(cache)))  # keep memory bounded, not the width in use
        result = _wrap_complete_detailed(self._lines[index], width)
        cache[width] = result
        return result

    def _wrap_open_line(self, index: int, line: list[Run], width: int) -> _WrapResult:
        """Word-wrap the growing last logical line, feeding its wrapper only new runs."""
        indent, indent_runs = _continuation_for(line, width)
        state: WordWrapper | None = None
        fed = 0
        if self._open_wrap is not None:
            open_index, open_fed, open_state = self._open_wrap
            if (
                open_index == index
                and open_fed <= len(line)
                and open_state.width == width
                and open_state.indent_text == indent
            ):
                state, fed = open_state, open_fed
        if state is None:
            state = WordWrapper(width, indent, indent_runs)
        state.feed(line[fed:])
        self._open_wrap = (index, len(line), state)
        rows, joins = state.snapshot_detailed()
        return cast(list[StyleAndTextTuples], rows), joins

    def _replace_open_rows(
        self, index: int, wrapped: list[StyleAndTextTuples], joins: list[str]
    ) -> None:
        """Replace only the tail rows that changed; completed wrap rows stay shared."""
        old = self._wrapped_cache[index]
        start = self._visual_offsets[index]
        common = 0
        while common < min(len(old), len(wrapped)) and old[common] == wrapped[common]:
            common += 1
        end = start + len(old)
        self._visual_lines[start + common : end] = wrapped[common:]
        self._visual_joins[start + common : end] = joins[common:]
        self._wrapped_cache[index] = wrapped

    def _wrap_live(self, width: int) -> _WrapResult:
        """The streaming preview, fed only the suffix since the previous frame."""
        plain = "".join(text for _style, text in self._live)
        if not plain:
            self._live_wrap = None
            return [], []
        indent, indent_runs = _continuation_for(self._live, width)
        state: WordWrapper | None = None
        if self._live_wrap is not None:
            old_width, fed_text, fed_key, old_state = self._live_wrap
            if (
                old_width == width
                and old_state.indent_text == indent
                and plain.startswith(fed_text)
                and _runs_style_key(self._live, len(fed_text)) == fed_key
            ):
                state = old_state
                state.feed(_slice_runs(self._live, len(fed_text), len(plain)))
        if state is None:
            state = WordWrapper(width, indent, indent_runs)
            state.feed(self._live)
        rows, joins = state.snapshot_detailed()
        self._live_wrap = (width, plain, _runs_style_key(self._live, len(plain)), state)
        return cast(list[StyleAndTextTuples], rows), joins

    def _sync_wrap(self, width: int) -> None:
        width = max(1, width)
        count = self._displayed_logical_count()
        anchor: tuple[int, int] | None = None
        if width != self._wrap_width:
            if self._wrap_width:
                self._reset_selection()  # the rows re-wrap: their numbers mean other text
                self._reset_scrollbar_drag()
                if not self.follow and self._visual_offsets:
                    # Scrolled up: keep the text at the top of the view there, not the
                    # row number (which after re-wrapping is somewhere else entirely).
                    index = bisect_right(self._visual_offsets, self.scroll_top) - 1
                    if index >= 0:
                        row = self.scroll_top - self._visual_offsets[index]
                        anchor = (index, row * self._wrap_width // width)
            self._wrap_width = width
            self._forget_wraps()
            self._live_wrap = None

        dirty = min(self._dirty_from, len(self._wrapped_cache), count)
        if dirty < count:
            if (
                dirty == count - 1
                and len(self._wrapped_cache) == count
                and len(self._visual_offsets) == count
            ):
                # The common streaming case: only the open line's tail rows can change.
                wrapped, joins = self._wrap_open_line(dirty, self._lines[dirty], width)
                self._replace_open_rows(dirty, wrapped, joins)
            else:
                if dirty < len(self._wrapped_cache):
                    cut = self._visual_offsets[dirty]
                    del self._visual_lines[cut:]
                    del self._visual_joins[cut:]
                    del self._wrapped_cache[dirty:]
                    del self._visual_offsets[dirty:]
                elif dirty == 0:
                    self._visual_lines.clear()
                    self._visual_joins.clear()
                    self._wrapped_cache.clear()
                    self._visual_offsets.clear()

                for i in range(dirty, count):
                    self._visual_offsets.append(len(self._visual_lines))
                    if i < len(self._lines) - 1:
                        wrapped, joins = self._wrap_complete_cached(i, width)
                    else:
                        wrapped, joins = self._wrap_open_line(i, self._lines[i], width)
                    self._wrapped_cache.append(wrapped)
                    self._visual_lines.extend(wrapped)
                    self._visual_joins.extend(joins)

        if not self._visual_lines:
            self._visual_lines = [[]]
            self._visual_joins = [""]
        self._dirty_from = count
        if self._live:
            self._live_lines, self._live_joins = self._wrap_live(width)
        else:
            self._live_lines = []
            self._live_joins = []
        self.total_visual_lines = len(self._visual_lines) + len(self._live_lines)
        if anchor is not None and anchor[0] < len(self._visual_offsets):
            index, row = anchor
            self.scroll_top = self._visual_offsets[index] + min(
                row, len(self._wrapped_cache[index]) - 1
            )

    def scroll_by(self, delta: int) -> bool:
        max_top = self.max_scroll
        target = max(0, min(max_top, self.scroll_top + delta))
        if delta < 0 and target < max_top:
            self.follow = False
        elif target >= max_top:
            self.follow = True
        changed = target != self.scroll_top
        self.scroll_top = target
        return changed

    def scroll_page_up(self) -> bool:
        step = max(1, self.last_height - 2)
        return self.scroll_by(-step)

    def scroll_page_down(self) -> bool:
        step = max(1, self.last_height - 2)
        return self.scroll_by(step)

    def scroll_to_bottom(self) -> bool:
        max_top = self.max_scroll
        was_following = self.follow
        self.follow = True
        changed = self.scroll_top != max_top or not was_following
        self.scroll_top = max_top
        return changed

    def scroll_to_top(self) -> bool:
        self.follow = False
        changed = self.scroll_top != 0
        self.scroll_top = 0
        return changed

    # -- scrollbar mouse interaction ---------------------------------------------------

    def _scrollbar_thumb(self, height: int) -> tuple[int, int] | None:
        """The thumb's first row and height in a track ``height`` rows tall, using the
        same proportions as ``ScrollbarMargin`` renders them; nothing when all fits."""
        content = self.total_visual_lines
        if height <= 0 or content <= height:
            return None
        thumb_height = int(min(height, max(1, height * height / content)))
        thumb_top = int(height * self.scroll_top / content)
        return thumb_top, thumb_height

    def _scrollbar_mouse(
        self, mouse_event: MouseEvent, row: float, height: int
    ) -> NotImplementedOrNone:
        """Scroll for a mouse event in the scrollbar's column. ``row`` is viewport-local."""
        kind = mouse_event.event_type
        if kind in _WHEEL:
            self.scroll_by(_WHEEL[kind])
            return None

        if kind == MouseEventType.MOUSE_DOWN:
            if mouse_event.button not in (MouseButton.LEFT, MouseButton.UNKNOWN):
                return NotImplemented
            thumb = self._scrollbar_thumb(height)
            if thumb is None:
                return NotImplemented
            top, thumb_height = thumb
            row = max(0.0, min(height - 1.0, row))
            if top <= row < top + thumb_height:
                self._scrollbar_drag_offset = row - top
                self._scrollbar_drag_anchor = None
            else:
                if row < top:
                    self.scroll_page_up()
                else:
                    self.scroll_page_down()
                self._scrollbar_drag_offset = 0.0
                self._scrollbar_drag_anchor = (row, self.scroll_top)
            return None

        if kind == MouseEventType.MOUSE_MOVE:
            if self._scrollbar_drag_offset is None:
                return NotImplemented
            if mouse_event.button not in (MouseButton.LEFT, MouseButton.UNKNOWN):
                self._reset_scrollbar_drag()
                return None
            content = self.total_visual_lines
            if height <= 0 or content <= height:
                self._reset_scrollbar_drag()
                return None
            row = max(0.0, min(height - 1.0, row))
            thumb = self._scrollbar_thumb(height)
            assert thumb is not None
            travel = max(1, height - thumb[1])
            if self._scrollbar_drag_anchor is not None:
                anchor_row, anchor_scroll = self._scrollbar_drag_anchor
                target = anchor_scroll + round((row - anchor_row) * self.max_scroll / travel)
            else:
                thumb_top = max(0.0, min(float(travel), row - self._scrollbar_drag_offset))
                target = round(thumb_top * self.max_scroll / travel)
            self.scroll_by(target - self.scroll_top)
            return None

        if kind == MouseEventType.MOUSE_UP:
            if self._scrollbar_drag_offset is None:
                return NotImplemented
            self._reset_scrollbar_drag()
            return None
        return NotImplemented

    @override
    def is_focusable(self) -> bool:
        return False

    @override
    def create_content(self, width: int, height: int) -> UIContent:
        resized = max(1, width) != self.last_width or max(1, height) != self.last_height
        self.last_width = max(1, width)
        self.last_height = max(1, height)
        if resized:
            self._reset_scrollbar_drag()
        self._sync_wrap(self.last_width)
        max_top = self.max_scroll
        if self.follow:
            self.scroll_top = max_top
        else:
            self.scroll_top = max(0, min(self.scroll_top, max_top))
        self._rendered_scroll_top = self.scroll_top
        visual = self._visual_lines
        live = self._live_lines
        known = len(visual)
        total = known + len(live)
        cursor_y = min(self.scroll_top, total - 1)
        width = self.last_width
        sel = self._normalized_selection()

        def get_line(i: int) -> StyleAndTextTuples:
            line = visual[i] if i < known else live[i - known]
            if sel is not None and sel[0] <= i <= sel[2]:
                return _mark_selection(line, i, sel)
            if line and FILL in line[-1][0]:  # a tinted line runs to the edge
                used = sum(cell_width(fragment[1]) for fragment in line)
                if used < width:
                    return [*line, (line[-1][0], " " * (width - used))]
            return line

        return UIContent(
            get_line=get_line,
            line_count=total,
            cursor_position=Point(x=0, y=cursor_y),
            show_cursor=False,
        )

    # -- mouse drag selection ----------------------------------------------------------

    def _view(self) -> _RowsView:
        """The rows now: the ones frozen at the start of a drag, else the live ones."""
        if self._frozen is not None:
            return self._frozen
        return _RowsView(
            self._visual_lines,
            self._visual_offsets,
            self._visual_joins,
            self._live_lines,
            self._live_joins,
            len(self._lines),
        )

    def _freeze(self) -> _RowsView:
        """A copy of the rows that no streaming write changes: every row but the open
        line's is never touched again, so only its rows are copied."""
        rows, offsets = list(self._visual_lines), list(self._visual_offsets)
        joins = list(self._visual_joins)
        start = offsets[-1] if offsets else 0
        rows[start:] = [list(row) for row in rows[start:]]
        live = [list(row) for row in self._live_lines]
        live_joins = list(self._live_joins)
        return _RowsView(rows, offsets, joins, live, live_joins, len(self._lines))

    def _normalized_selection(self) -> tuple[int, int, int, int] | None:
        """The selection as (first row, first character, last row, end), the end being
        the boundary after the last selected character: None when there is none or it
        is empty. The mouse names the character it is over, and a position past the end
        of a row names its last character: a drag that ends on or beyond it takes it."""
        if self._sel_anchor is None or self._sel_point is None:
            return None
        a, b = sorted((self._sel_anchor, self._sel_point))
        if a == b:
            return None
        size = len(self._view().plain(b[0]))
        return a[0], a[1], b[0], size if b[1] >= size - 1 else b[1]

    def selection_text(self) -> str:
        """The selected text, plain: no colours, none of the decoration the chat itself
        drew (marked ``class:deco``), nothing else left out. Visual rows of one wrapped
        logical line join with the whitespace the wrap stood for; separate logical lines
        with one newline."""
        sel = self._normalized_selection()
        if sel is None:
            return ""
        r1, c1, r2, c2 = sel
        view = self._view()
        parts: list[str] = []
        prev_logical = -1
        for r in range(r1, min(r2, view.total - 1) + 1):
            logical = view.logical(r)
            if r > r1:
                if logical != prev_logical:
                    parts.append("\n")
                else:
                    parts.append(view.join(r))
            prev_logical = logical
            parts.append(_slice_row(view.row(r), c1 if r == r1 else 0, c2 if r == r2 else 1 << 30))
        return "".join(parts)

    @override
    def mouse_handler(self, mouse_event: MouseEvent) -> NotImplementedOrNone:
        kind = mouse_event.event_type
        if kind in _WHEEL:
            self.scroll_by(_WHEEL[kind])
            return None
        if self._scrollbar_drag_offset is not None and kind in (
            MouseEventType.MOUSE_MOVE,
            MouseEventType.MOUSE_UP,
        ):
            # The pointer may leave the scrollbar column during a drag. In the content
            # it arrives as a document row of the frame that translated it; the visible
            # row is that minus the scroll position fixed in that frame.
            return self._scrollbar_mouse(
                mouse_event, mouse_event.position.y - self._rendered_scroll_top, self.last_height
            )
        if kind == MouseEventType.MOUSE_DOWN and self._scrollbar_drag_offset is not None:
            # Terminals can lose a release outside the transcript. A new press ends any
            # stale scrollbar drag instead of letting it capture the next selection.
            self._reset_scrollbar_drag()
        pos = (mouse_event.position.y, mouse_event.position.x)
        if kind == MouseEventType.MOUSE_DOWN:
            if mouse_event.button in (MouseButton.LEFT, MouseButton.UNKNOWN):
                self._frozen = self._freeze()
                self._sel_anchor = self._sel_point = pos
                return None
            return NotImplemented
        if kind == MouseEventType.MOUSE_MOVE:
            if mouse_event.button == MouseButton.LEFT and self._sel_anchor is not None:
                self._sel_point = pos
                return None  # repaint with the highlight
            return NotImplemented
        if kind == MouseEventType.MOUSE_UP:
            if self._sel_anchor is None:
                return NotImplemented
            text = self.selection_text()
            self._frozen = None
            if text and self.on_copy is not None:
                self.on_copy(text)
            return None
        return NotImplemented


class _RowsView(NamedTuple):
    """The visual rows of the conversation, for turning a selection into text."""

    rows: list[StyleAndTextTuples]
    offsets: list[int]  # the first visual row of each logical line
    joins: list[str]  # whitespace elided before each visual row of one logical line
    live: list[StyleAndTextTuples]  # the answer line still streaming, after the rows
    live_joins: list[str]
    logical_count: int

    @property
    def total(self) -> int:
        return len(self.rows) + len(self.live)

    def row(self, number: int) -> StyleAndTextTuples:
        known = len(self.rows)
        if number < known:
            return self.rows[number]
        return self.live[number - known] if number - known < len(self.live) else []

    def plain(self, number: int) -> str:
        return "".join(fragment[1] for fragment in self.row(number))

    def join(self, number: int) -> str:
        known = len(self.rows)
        if number < known:
            return self.joins[number] if number < len(self.joins) else ""
        live_number = number - known
        return self.live_joins[live_number] if live_number < len(self.live_joins) else ""

    def logical(self, number: int) -> int:
        """Rows of one wrapped logical line share its index; the streaming line counts
        as one logical line."""
        if number < len(self.rows):
            return max(bisect_right(self.offsets, number) - 1, 0)
        return self.logical_count


def _slice_row(row: StyleAndTextTuples, start: int, end: int) -> str:
    """The characters ``start`` .. ``end`` of a row, the decoration among them left out."""
    out: list[str] = []
    pos = 0
    for style, text, *_rest in row:
        s = min(max(start - pos, 0), len(text))
        e = min(max(end - pos, 0), len(text))
        if e > s and DECO not in style:
            out.append(text[s:e])
        pos += len(text)
    return "".join(out)


def _mark_selection(
    line: StyleAndTextTuples, row: int, sel: tuple[int, int, int, int]
) -> StyleAndTextTuples:
    """The fragments of ``line`` with the selected character range styled
    ``class:selected`` — the highlight the drag paints."""
    start = sel[1] if row == sel[0] else 0
    end = sel[3] if row == sel[2] else 1 << 30
    out: list[Run] = []
    pos = 0
    for style, text, *_rest in line:
        s = min(max(start - pos, 0), len(text))
        e = min(max(end - pos, 0), len(text))
        extend(out, style, text[:s])
        if e > s:
            extend(out, f"{style} class:selected".strip(), text[s:e])
        extend(out, style, text[e:])
        pos += len(text)
    return cast(StyleAndTextTuples, out)


class _QuietScrollbar(ScrollbarMargin):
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


class _TranscriptWindow(Window):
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
        if not isinstance(control, _TranscriptControl):
            return
        widths = [self._get_margin_width(margin) for margin in self.right_margins]
        move_x = write_position.width - sum(widths)
        for margin, width in zip(self.right_margins, widths, strict=True):
            if width > 0 and isinstance(margin, _QuietScrollbar):
                x_min = write_position.xpos + move_x
                y_min = write_position.ypos
                height = write_position.height

                def scrollbar_mouse(
                    mouse_event: MouseEvent,
                    *,
                    _y_min: int = y_min,
                    _height: int = height,
                ) -> NotImplementedOrNone:
                    return control._scrollbar_mouse(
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
