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

from karox6.tui_text import cell_width, narrow

Run = tuple[str, str]  # (style, text); the style is opaque to the wrapper


class _Piece(NamedTuple):
    style: str
    text: str
    width: int


_QUOTE_PREFIX = re.compile(r"^((?:\s*[│|>]\s+)+)")
_BULLET_PREFIX = re.compile(r"^(\s*[-*+•]\s+(?:\[[ xX]\]\s+)?)")
_NUMBERED_PREFIX = re.compile(r"^(\s*\d{1,3}[.)]\s+)")
_LEADING_SPACE = re.compile(r"^\s+")
_TOKEN = re.compile(r"\s+|\S+")
_MARKER_ONLY = re.compile(r"(?:[-*+•](?:\[[ xX]\])?|\d{1,3}[.)]|[│|>]+)")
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


def continuation_fits(width: int, indent_width: int) -> bool:
    """Whether an indent still leaves room for one wide (two-cell) character."""
    return indent_width <= max(width - 2, 0)


def _extend(line: list[Run], style: str, text: str) -> None:
    if not text:
        return
    if line and line[-1][0] == style:
        line[-1] = (style, line[-1][1] + text)
    else:
        line.append((style, text))


def _piece(style: str, text: str) -> _Piece:
    return _Piece(style, text, cell_width(text))


def _pieces_text(pieces: list[_Piece]) -> str:
    return "".join(piece.text for piece in pieces)


def _pieces_width(pieces: list[_Piece]) -> int:
    return sum(piece.width for piece in pieces)


def _split_pieces_chars(pieces: list[_Piece], count: int) -> tuple[list[_Piece], list[_Piece]]:
    """Split at ``count`` characters (not cells), keeping the styles on both sides."""
    head: list[_Piece] = []
    tail: list[_Piece] = []
    left = max(count, 0)
    for piece in pieces:
        if left <= 0:
            tail.append(piece)
            continue
        size = len(piece.text)
        if size <= left:
            head.append(piece)
            left -= size
            continue
        first, rest = piece.text[:left], piece.text[left:]
        if first:
            head.append(_piece(piece.style, first))
        if rest:
            tail.append(_piece(piece.style, rest))
        left = 0
    return head, tail


def _narrow_punctuation_cut(pieces: list[_Piece], fit: int) -> int:
    """The last break punctuation in the first ``fit`` cells of one-cell text."""
    punctuation = 0
    pos = 0
    left = fit
    for piece in pieces:
        take = min(len(piece.text), left)
        if take:
            part = piece.text[:take]
            for mark in _BREAK_AFTER:
                index = part.rfind(mark)
                if index >= 0:
                    candidate = pos + index + 1
                    if candidate > 1:
                        punctuation = max(punctuation, candidate)
            pos += take
            left -= take
        if left <= 0:
            break
    return punctuation


def _split_wide(
    pieces: list[_Piece], room: int, prefer_break: bool
) -> tuple[list[_Piece], list[_Piece]]:
    used = 0
    fit = 0
    punctuation = 0
    stop = False
    for piece in pieces:
        if stop:
            break
        for char in piece.text:
            width = cell_width(char)
            if fit and used + width > room:
                stop = True
                break
            if not fit and width > room:
                stop = True
                break
            used += width
            fit += 1
            if prefer_break and char in _BREAK_AFTER and fit > 1:
                punctuation = fit
    cut = punctuation if punctuation > 1 else fit
    return _split_pieces_chars(pieces, cut)


def _split_pieces(
    pieces: list[_Piece], room: int, prefer_break: bool
) -> tuple[list[_Piece], list[_Piece]]:
    """The leading part of ``pieces`` fitting ``room`` cells, and the rest.

    One-cell text is sliced in bulk. Wide text needs its width tables, but only for the
    overlong word being split. The preferred cut is after the last hyphen or slash in
    the fitting part. If even the first character does not fit, the head is empty; the
    caller can move it to a row with more room (or keep it whole when no row can fit it).
    """
    if room <= 0:
        return [], list(pieces)
    if all(narrow(piece.text) for piece in pieces):
        fit = min(room, sum(len(piece.text) for piece in pieces))
        punctuation = _narrow_punctuation_cut(pieces, fit) if prefer_break else 0
        return _split_pieces_chars(pieces, punctuation if punctuation > 1 else fit)
    return _split_wide(pieces, room, prefer_break)


def _fit_width(pieces: list[_Piece], room: int) -> list[_Piece]:
    """As much of ``pieces`` as fits in ``room`` cells (for indentation/trailing space)."""
    out: list[_Piece] = []
    left = max(room, 0)
    for piece in pieces:
        if piece.width == 0:
            out.append(piece)
        elif left <= 0:
            break
        elif piece.width <= left:
            out.append(piece)
            left -= piece.width
        else:
            head, _tail = _split_pieces([piece], left, prefer_break=False)
            out.extend(head)
            break
    return out


class WordWrapper:
    """Incrementally wrapped single logical line.

    ``feed`` accepts newly arrived text. Runs must be append-only for one logical line.
    Completed words are laid out once; ``snapshot`` adds the still-open word without
    mutating that stable layout, so streaming the same text in pieces gives the same rows
    as wrapping it at once.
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
        if not continuation_fits(self.width, self.indent_width):
            self.indent_text = ""
            self.indent_width = 0
            self.indent_runs: list[Run] = []
        elif indent_runs is not None:
            self.indent_runs = list(indent_runs)
        else:
            self.indent_runs = [("", continuation)] if continuation else []

        self.rows: list[list[Run]] = [[]]
        self.joins: list[str] = [""]  # whitespace elided before each visual row
        self.col = 0  # cells used on the last row, including a virtual indent
        self.row_has_text = False
        self.pending: list[_Piece] = []  # whitespace waiting to hear if the next word fits
        self.pending_width = 0
        self.word: list[_Piece] = []  # the current, possibly incomplete word
        self.word_width = 0
        self._leading = True  # only whitespace has been seen on this logical line
        self._split_row = False  # the current row is a fragment of a hard-split word

    def feed(self, runs: list[Run]) -> None:
        """Append newly arrived text. Runs must be append-only for one logical line."""
        for style, text in runs:
            one_cell = narrow(text)
            for match in _TOKEN.finditer(text):
                chunk = match.group(0)
                width = len(chunk) if one_cell else cell_width(chunk)
                piece = _Piece(style, chunk, width)
                if chunk[0].isspace():
                    self._flush_word()
                    if self._leading:
                        self._leading_space(piece)
                    else:
                        self.pending.append(piece)
                        self.pending_width += piece.width
                else:
                    self._leading = False
                    self.word.append(piece)
                    self.word_width += piece.width

    def flush(self) -> None:
        """Treat the text as complete and place its last word and trailing spaces."""
        self._flush_word()
        self._emit_trailing()

    def snapshot(self) -> list[list[Run]]:
        """Rows as they look now, including the still-open word, without committing it."""
        return self.snapshot_detailed()[0]

    def snapshot_detailed(self) -> tuple[list[list[Run]], list[str]]:
        """The snapshot rows and the whitespace each continuation row stands for."""
        rows = list(self.rows)
        rows[-1] = list(rows[-1])
        clone = copy.copy(self)
        clone.rows = rows
        clone.joins = list(self.joins)
        clone.flush()
        return clone.rows, clone.joins

    def _emit_trailing(self) -> None:
        """Whitespace at the end of a logical line is real text, not a wrap break.

        Cells beyond the row width are invisible anyway; adding another visual row only
        for spaces would make the transcript look as though the answer had blank lines.
        """
        fitting = _fit_width(self.pending, self.width - self.col)
        self._emit(fitting, text=False)
        self.pending = []
        self.pending_width = 0

    # -- placement --------------------------------------------------------------------

    def _flush_word(self) -> None:
        if not self.word:
            return
        self._place_word(self.word, self.word_width)
        self.word = []
        self.word_width = 0

    def _place_word(self, pieces: list[_Piece], width: int) -> None:
        fresh_capacity = max(self.width - self.indent_width, 1)
        if self.col + self.pending_width + width <= self.width:
            self._emit(self.pending, text=False)
            self._emit(pieces, text=True)
        elif width <= fresh_capacity:
            # A word that fits on a fresh line moves there whole; the whitespace that
            # separated it is the line break and is not drawn at the start of the row.
            self._new_row(_pieces_text(self.pending))
            self._emit(pieces, text=True)
        else:
            # Only now may a word be cut. Starting it on a fresh row gives its pieces
            # the full usable width instead of a meaningless short tail on this row —
            # except a bare list/quote marker, which must not become an orphan.
            marker = self._row_is_marker_only()
            if self.row_has_text and not marker:
                self._new_row(_pieces_text(self.pending))
            elif self.col + self.pending_width <= self.width:
                self._emit(self.pending, text=False)
            else:
                # Even beside a marker, do not paint whitespace beyond the row width.
                self._new_row(_pieces_text(self.pending))
            self._emit_long(pieces)
        self.pending = []
        self.pending_width = 0

    def _row_is_marker_only(self) -> bool:
        if self._split_row:
            return False
        text = "".join(part for _style, part in self.rows[-1])
        compact = "".join(char for char in text if not char.isspace())
        return bool(compact and _MARKER_ONLY.fullmatch(compact))

    def _emit_long(self, pieces: list[_Piece]) -> None:
        remaining = list(pieces)
        remaining_width = _pieces_width(remaining)
        while remaining and remaining_width > self.width - self.col:
            room = self.width - self.col
            if room <= 0:
                if not self.row_has_text and self._clear_prefix_for_room():
                    continue
                self._new_row()
                continue
            piece, tail = _split_pieces(remaining, room, prefer_break=True)
            if not piece:
                if self._clear_prefix_for_room():
                    continue
                if self.row_has_text:
                    self._new_row()
                    continue
                if self.col == 0:
                    # A character wider than even a full row is kept whole rather than dropped.
                    piece, tail = _split_pieces_chars(remaining, 1)
                if not piece:
                    self._new_row()
                    continue
            remaining = tail
            piece_width = _pieces_width(piece)
            self._emit(piece, text=True)
            self._split_row = True
            remaining_width -= piece_width
            if remaining:
                self._new_row()
        if remaining:
            self._emit(remaining, text=True)
            self._split_row = True

    def _clear_prefix_for_room(self) -> bool:
        """Drop whitespace/decoration that leaves no room for a wide character."""
        if self.row_has_text or self.col == 0:
            return False
        self.rows[-1].clear()
        self.col = 0
        if self.indent_width:
            self.indent_text = ""
            self.indent_width = 0
            self.indent_runs = []
        return True

    def _emit(self, pieces: list[_Piece], *, text: bool) -> None:
        if not pieces:
            return
        row = self.rows[-1]
        if len(pieces) == 1:
            piece = pieces[0]
            _extend(row, piece.style, piece.text)
            self.col += piece.width
            if text:
                self.row_has_text = True
            return
        index = 0
        while index < len(pieces):
            style = pieces[index].style
            parts: list[str] = []
            width = 0
            while index < len(pieces) and pieces[index].style == style:
                parts.append(pieces[index].text)
                width += pieces[index].width
                index += 1
            _extend(row, style, "".join(parts))
            self.col += width
        if text:
            self.row_has_text = True

    def _new_row(self, join: str = "") -> None:
        row: list[Run] = []
        for style, text in self.indent_runs:
            _extend(row, style, text)
        self.rows.append(row)
        self.joins.append(join)
        self.col = self.indent_width
        self.row_has_text = False
        self._split_row = False

    def _leading_space(self, piece: _Piece) -> None:
        # Leading whitespace is the line's indentation, not a separator. Extra cells
        # beyond the width are invisible anyway, so dropping them is safer than a row
        # that can never fit a word.
        self._emit(_fit_width([piece], self.width - self.col), text=False)


def _merged_runs(runs: list[Run]) -> list[Run]:
    out: list[Run] = []
    for style, text in runs:
        _extend(out, style, text)
    return out


def _fast_narrow_rows(text: str, width: int) -> tuple[list[str], list[str]]:
    """The same wrapping as ``WordWrapper`` for one-run, one-cell text without an indent."""
    rows = [""]
    joins = [""]
    col = 0
    row_has_text = False
    pending = ""
    leading = True
    split_row = False

    def new_row(join: str = "") -> None:
        nonlocal col, row_has_text, split_row
        rows.append("")
        joins.append(join)
        col = 0
        row_has_text = False
        split_row = False

    def marker_only() -> bool:
        if split_row:
            return False
        compact = "".join(char for char in rows[-1] if not char.isspace())
        return bool(compact and _MARKER_ONLY.fullmatch(compact))

    def emit_long(word: str) -> None:
        nonlocal col, row_has_text, split_row
        remaining = word
        while remaining and len(remaining) > width - col:
            room = width - col
            if room <= 0:
                if not row_has_text and col:
                    rows[-1] = ""
                    col = 0
                    continue
                new_row()
                continue
            fit = min(room, len(remaining))
            punctuation = 0
            fitting = remaining[:fit]
            for mark in _BREAK_AFTER:
                index = fitting.rfind(mark)
                if index >= 0 and index + 1 > 1:
                    punctuation = max(punctuation, index + 1)
            cut = punctuation if punctuation > 1 else fit
            piece, remaining = remaining[:cut], remaining[cut:]
            rows[-1] += piece
            col += len(piece)
            row_has_text = True
            split_row = True
            if remaining:
                new_row()
        if remaining:
            rows[-1] += remaining
            col += len(remaining)
            row_has_text = True
            split_row = True

    for match in _TOKEN.finditer(text):
        chunk = match.group(0)
        if chunk[0].isspace():
            if leading:
                take = min(len(chunk), width - col)
                rows[-1] += chunk[:take]
                col += take
            else:
                pending = chunk
            continue
        leading = False
        word_width = len(chunk)
        if col + len(pending) + word_width <= width:
            rows[-1] += pending + chunk
            col += len(pending) + word_width
            row_has_text = True
        elif word_width <= width:
            new_row(pending)
            rows[-1] += chunk
            col = word_width
            row_has_text = True
        else:
            marker = marker_only()
            if row_has_text and not marker:
                new_row(pending)
            elif col + len(pending) <= width:
                rows[-1] += pending
                col += len(pending)
            else:
                new_row(pending)
            emit_long(chunk)
        pending = ""
    if pending:
        take = min(len(pending), width - col)
        rows[-1] += pending[:take]
    return rows, joins


def wrap_runs_detailed(
    runs: list[Run],
    width: int,
    continuation: str = "",
    indent_runs: list[Run] | None = None,
) -> tuple[list[list[Run]], list[str]]:
    """Wrapped rows plus the whitespace elided at each continuation row's start."""
    effective = max(width, 1)
    merged = _merged_runs(runs)
    if sum(cell_width(text) for _style, text in runs) <= effective:
        return [merged], [""]
    if len(merged) == 1 and not continuation and not indent_runs:
        style, text = merged[0]
        if narrow(text):
            narrow_rows, joins = _fast_narrow_rows(text, effective)
            return [[(style, row)] if row else [] for row in narrow_rows], joins
    wrapper = WordWrapper(width, continuation, indent_runs)
    wrapper.feed(runs)
    wrapper.flush()
    return wrapper.rows, wrapper.joins


def wrap_runs(
    runs: list[Run],
    width: int,
    continuation: str = "",
    indent_runs: list[Run] | None = None,
) -> list[list[Run]]:
    """Wrap complete styled runs to ``width`` terminal cells."""
    return wrap_runs_detailed(runs, width, continuation, indent_runs)[0]


def wrap_plain(text: str, width: int, continuation: str | None = None) -> list[str]:
    """Plain ``text`` wrapped by display width, honouring list/quote indentation."""
    if width <= 0:
        return [text]
    indent = continuation_indent(text) if continuation is None else continuation
    rows = wrap_runs([("", text)], width, indent)
    return ["".join(part for _style, part in row) for row in rows]
