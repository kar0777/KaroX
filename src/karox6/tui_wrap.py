"""Word-aware wrapping of terminal text.

The wrapper works on styled runs but only looks at printable text and terminal cell
widths. Whitespace is the preferred break point; a word is cut only when it cannot fit
on a fresh line, and then hyphens and slashes are preferred over cutting inside a name.
``WordWrapper`` can also consume a line incrementally: completed words are stable, while
the word still being streamed is placed only in snapshots until more text arrives.
"""

from __future__ import annotations

import copy
import re
from typing import NamedTuple

from karox6.tui_text import cell_width

Run = tuple[str, str]  # (style, text); the style is opaque to the wrapper


class _Cell(NamedTuple):
    style: str
    char: str
    width: int


_QUOTE_PREFIX = re.compile(r"^((?:\s*[│|>]\s+)+)")
_BULLET_PREFIX = re.compile(r"^(\s*[-*+•]\s+(?:\[[ xX]\]\s+)?)")
_NUMBERED_PREFIX = re.compile(r"^(\s*\d{1,3}[.)]\s+)")
_LEADING_SPACE = re.compile(r"^\s+")
_BREAK_AFTER = "-/\\"


def continuation_indent(text: str) -> str:
    """The visual prefix continuation lines of ``text`` should keep.

    List markers are replaced by spaces (``- item`` continues below ``item``); quotes
    repeat their bar, so the continuation still reads as a quote. Other indented text
    keeps the same indentation. The result may be wider than a very narrow terminal: the
    wrapper disables it then instead of leaving no room for text.
    """
    quote = _QUOTE_PREFIX.match(text)
    if quote:
        return quote.group(1)
    for pattern in (_BULLET_PREFIX, _NUMBERED_PREFIX):
        marker = pattern.match(text)
        if marker:
            return " " * cell_width(marker.group(1))
    leading = _LEADING_SPACE.match(text)
    return leading.group(0) if leading else ""


def _extend(line: list[Run], style: str, text: str) -> None:
    if not text:
        return
    if line and line[-1][0] == style:
        line[-1] = (style, line[-1][1] + text)
    else:
        line.append((style, text))


class WordWrapper:
    """Incrementally wrapped single logical line.

    ``feed`` accepts newly appended runs any number of times. Completed words are laid
    out once; ``snapshot`` adds the still-open word without mutating that stable layout,
    so streaming the same text in pieces gives the same rows as wrapping it at once.
    """

    def __init__(
        self,
        width: int,
        continuation: str = "",
        indent_runs: list[Run] | None = None,
    ) -> None:
        self.width = max(1, width)
        self.indent_text = continuation
        self.indent_width = cell_width(continuation)
        if self.indent_width >= self.width:
            self.indent_text = ""
            self.indent_width = 0
            self.indent_runs: list[Run] = []
        elif indent_runs is not None:
            self.indent_runs = list(indent_runs)
        else:
            self.indent_runs = [("", continuation)] if continuation else []

        self.rows: list[list[Run]] = [[]]
        self.col = 0  # cells used on the last row, including a virtual indent
        self.row_has_text = False
        self.pending: list[_Cell] = []  # whitespace waiting to hear if the next word fits
        self.pending_width = 0
        self.word: list[_Cell] = []  # the current, possibly incomplete word
        self.word_width = 0
        self._leading = True  # only whitespace has been seen on this logical line

    def feed(self, runs: list[Run]) -> None:
        """Append newly arrived text. Runs must be append-only for one logical line."""
        for style, text in runs:
            for char in text:
                cell = _Cell(style, char, cell_width(char))
                if char.isspace():
                    self._flush_word()
                    if self._leading:
                        self._leading_space(cell)
                    else:
                        self.pending.append(cell)
                        self.pending_width += cell.width
                else:
                    self._leading = False
                    self.word.append(cell)
                    self.word_width += cell.width

    def flush(self) -> None:
        """Treat the text as complete and place its last word and trailing spaces."""
        self._flush_word()
        self._emit_trailing()

    def snapshot(self) -> list[list[Run]]:
        """Rows as they look now, including the still-open word, without committing it."""
        rows = list(self.rows)
        rows[-1] = list(rows[-1])
        clone = copy.copy(self)
        clone.rows = rows
        clone.flush()
        return clone.rows

    def _emit_trailing(self) -> None:
        """Whitespace at the end of a logical line is real text, not a wrap break.

        Cells beyond the row width are invisible anyway; adding another visual row only
        for spaces would make the transcript look as though the answer had blank lines.
        """
        row = self.rows[-1]
        for cell in self.pending:
            if cell.width == 0 or self.col + cell.width <= self.width:
                _extend(row, cell.style, cell.char)
                self.col += cell.width
        self.pending = []
        self.pending_width = 0

    # -- placement --------------------------------------------------------------------

    def _flush_word(self) -> None:
        if not self.word:
            return
        self._place_word(self.word, self.word_width)
        self.word = []
        self.word_width = 0

    def _place_word(self, cells: list[_Cell], width: int) -> None:
        fresh_capacity = max(self.width - self.indent_width, 1)
        if self.col + self.pending_width + width <= self.width:
            self._emit(self.pending, text=False)
            self._emit(cells, text=True)
        elif width <= fresh_capacity:
            # A word that fits on a fresh line moves there whole; the whitespace that
            # separated it is the line break and is not drawn at the start of the row.
            self._new_row()
            self._emit(cells, text=True)
        else:
            # Only now may a word be cut. Starting it on a fresh row gives its pieces
            # the full usable width instead of a meaningless short tail on this row.
            if self.row_has_text:
                self._new_row()
            self._emit_long(cells)
        self.pending = []
        self.pending_width = 0

    def _emit_long(self, cells: list[_Cell]) -> None:
        remaining = cells
        remaining_width = sum(cell.width for cell in remaining)
        while remaining and remaining_width > self.width - self.col:
            room = self.width - self.col
            if room <= 0:
                self._new_row()
                continue
            count = _long_split(remaining, room)
            piece, remaining = remaining[:count], remaining[count:]
            piece_width = sum(cell.width for cell in piece)
            self._emit(piece, text=True)
            remaining_width -= piece_width
            if remaining:
                self._new_row()
        if remaining:
            self._emit(remaining, text=True)

    def _emit(self, cells: list[_Cell], *, text: bool) -> None:
        if not cells:
            return
        row = self.rows[-1]
        for cell in cells:
            _extend(row, cell.style, cell.char)
            self.col += cell.width
        if text:
            self.row_has_text = True

    def _new_row(self) -> None:
        row: list[Run] = []
        for style, text in self.indent_runs:
            _extend(row, style, text)
        self.rows.append(row)
        self.col = self.indent_width
        self.row_has_text = False

    def _leading_space(self, cell: _Cell) -> None:
        # Leading whitespace is the line's indentation, not a separator. Extra cells
        # beyond the width are invisible anyway, so dropping them is safer than a row
        # that can never fit a word.
        if cell.width == 0 or self.col + cell.width <= self.width:
            _extend(self.rows[-1], cell.style, cell.char)
            self.col += cell.width


def _long_split(cells: list[_Cell], room: int) -> int:
    """How many leading cells of a too-long word fit in ``room`` cells.

    The preferred cut is the last hyphen or slash in the fitting part (after it, so the
    punctuation stays at the end of the row). Without one, cut at the cell boundary. A
    wide character that cannot fit even an empty row is kept whole rather than dropped.
    """
    used = 0
    fit = 0
    punctuation = 0
    for index, cell in enumerate(cells):
        if fit and used + cell.width > room:
            break
        if not fit and cell.width > room:
            fit = 1
            break
        used += cell.width
        fit = index + 1
        if cell.char in _BREAK_AFTER and fit > 1:
            punctuation = fit
    if fit >= len(cells):
        return fit
    if punctuation > 1:
        return punctuation
    return max(fit, 1)


def wrap_runs(
    runs: list[Run],
    width: int,
    continuation: str = "",
    indent_runs: list[Run] | None = None,
) -> list[list[Run]]:
    """Wrap complete styled runs to ``width`` terminal cells."""
    wrapper = WordWrapper(width, continuation, indent_runs)
    wrapper.feed(runs)
    wrapper.flush()
    return wrapper.rows


def wrap_plain(text: str, width: int, continuation: str | None = None) -> list[str]:
    """Plain ``text`` wrapped by display width, honouring list/quote indentation."""
    if width <= 0:
        return [text]
    indent = continuation_indent(text) if continuation is None else continuation
    rows = wrap_runs([("", text)], width, indent)
    return ["".join(part for _style, part in row) for row in rows]
