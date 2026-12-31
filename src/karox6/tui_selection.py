"""Text selected with the mouse in the conversation."""

from __future__ import annotations

from bisect import bisect_right
from typing import NamedTuple, cast

from prompt_toolkit.formatted_text import StyleAndTextTuples

from karox6.tui_lines import WrappedText
from karox6.tui_pieces import extend
from karox6.tui_runs import DECO, Run

Span = tuple[int, int, int, int]  # first row, first character, last row, end


class RowsView(NamedTuple):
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


def slice_row(row: StyleAndTextTuples, start: int, end: int) -> str:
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


def mark_selection(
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


def view_of(text: WrappedText) -> RowsView:
    return RowsView(
        text.rows, text.offsets, text.joins, text.live_rows, text.live_joins, len(text.lines)
    )


def frozen_view(text: WrappedText) -> RowsView:
    """A copy of the rows that no streaming write changes: every row but the open line's
    is never touched again, so only its rows are copied."""
    start = text.offsets[-1] if text.offsets else 0
    return RowsView(
        text.rows[:start] + [list(row) for row in text.rows[start:]],
        list(text.offsets),
        list(text.joins),
        [list(row) for row in text.live_rows],
        list(text.live_joins),
        len(text.lines),
    )


class Selection:
    """A drag from an anchor to the current point, each a (row, character) on the screen."""

    def __init__(self, text: WrappedText) -> None:
        self.text = text
        self._anchor: tuple[int, int] | None = None
        self._point: tuple[int, int] | None = None
        # The rows as they were when the button went down: text that streams in (and a
        # markdown line that re-formats when its closing mark arrives) must not move
        # under a selection being dragged.
        self._frozen: RowsView | None = None

    @property
    def started(self) -> bool:
        return self._anchor is not None

    def start(self, point: tuple[int, int]) -> None:
        self._frozen = frozen_view(self.text)
        self._anchor = self._point = point

    def move(self, point: tuple[int, int]) -> None:
        self._point = point

    def release(self) -> str:
        """The button went up: the selected text (it stays marked)."""
        text = self.plain()
        self._frozen = None
        return text

    def _view(self) -> RowsView:
        return self._frozen if self._frozen is not None else view_of(self.text)

    def span(self, view: RowsView | None = None) -> Span | None:
        """What is selected, the end being the boundary after the last selected character:
        None when there is nothing or it is empty. The mouse names the character it is
        over, and a position past the end of a row names its last character: a drag that
        ends on or beyond it takes it."""
        if self._anchor is None or self._point is None:
            return None
        a, b = sorted((self._anchor, self._point))
        if a == b:
            return None
        size = len((view or self._view()).plain(b[0]))
        return a[0], a[1], b[0], size if b[1] >= size - 1 else b[1]

    def plain(self) -> str:
        """The selected text, plain: no colours, none of the decoration the chat itself
        drew (marked ``class:deco``), nothing else left out. Visual rows of one wrapped
        logical line join with the whitespace the wrap stood for; separate logical lines
        with one newline."""
        view = self._view()
        sel = self.span(view)
        if sel is None:
            return ""
        r1, c1, r2, c2 = sel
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
            parts.append(slice_row(view.row(r), c1 if r == r1 else 0, c2 if r == r2 else 1 << 30))
        return "".join(parts)
