"""Wraps styled text word by word, as it arrives."""

from __future__ import annotations

import copy

from karox6.tui_pieces import (
    _TOKEN,
    Run,
    _fit_width,
    _marker_only,
    _Piece,
    _pieces_text,
    _pieces_width,
    _split_pieces,
    _split_pieces_chars,
    continuation_fits,
    extend,
)
from karox6.tui_text import cell_width, narrow


class WordWrapper:
    """Incrementally wrapped single logical line.

    ``feed`` accepts newly arrived text. Runs must be append-only for one logical line.
    Completed words are laid out once; ``snapshot`` adds the still-open word without
    mutating that stable layout, so streaming the same text in pieces gives the same rows
    as wrapping it at once.
    """

    def __init__(
        self, width: int, continuation: str = "", indent_runs: list[Run] | None = None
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
        return _marker_only("".join(part for _style, part in self.rows[-1]))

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
                # A character wider than even a full row is kept whole rather than dropped.
                piece, tail = _split_pieces_chars(remaining, 1)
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
            extend(row, piece.style, piece.text)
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
            extend(row, style, "".join(parts))
            self.col += width
        if text:
            self.row_has_text = True

    def _new_row(self, join: str = "") -> None:
        row: list[Run] = []
        for style, text in self.indent_runs:
            extend(row, style, text)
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
