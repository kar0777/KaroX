"""The conversation's text: logical lines, and the rows they wrap into."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from typing import cast

from prompt_toolkit.formatted_text import StyleAndTextTuples

from karox6.tui_runs import (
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
from karox6.tui_text import cell_width
from karox6.tui_word_wrapper import WordWrapper

MAX_LOGICAL_LINES = 20_000
_TRIM_BATCH = 2_000


@dataclass
class _Block:
    """Tool output that Ctrl+O shows or folds."""

    start: int  # its first logical line
    count: int
    folded: str
    full: str


class WrappedText:
    """Text that grows at its end, wrapped only where it changed.

    A logical line is a list of styled runs. Text that streams into the last line is
    wrapped where the previous piece ended, so a long paragraph costs its new characters
    per frame, not its whole length (a 30,000-character paragraph took 11 s of CPU before).
    """

    def __init__(self, *, expanded: bool = False) -> None:
        self.lines: list[list[Run]] = [[]]
        self._chars = 0  # cells in the open (last) line, for tab stops
        self.trimmed = 0  # lines dropped from the top so far
        self.expanded = expanded
        self._blocks: list[_Block] = []

        self.width = 0
        self.rows: list[StyleAndTextTuples] = [[]]
        self.joins: list[str] = [""]  # whitespace elided before each row of one line
        self.offsets: list[int] = []  # the first row of each logical line
        self._wrapped: list[list[StyleAndTextTuples]] = []  # the rows of each logical line
        self._line_cache: list[dict[int, _WrapResult]] = [{}]
        self._dirty_from = 0
        # The open line's incremental word wrapper: (logical line index, runs fed, state).
        self._open_wrap: tuple[int, int, WordWrapper] | None = None

        self._live: list[Run] = []  # the answer's line still being streamed
        self.live_rows: list[StyleAndTextTuples] = []
        self.live_joins: list[str] = []
        # The live line's append-only wrapper: (width, text fed, style key, state).
        self._live_wrap: tuple[int, str, _StyleKey, WordWrapper] | None = None

    @property
    def total(self) -> int:
        return len(self.rows) + len(self.live_rows)

    # -- writing -------------------------------------------------------------------------

    def set_live(self, text: str) -> None:
        """Show ``text`` (one line, may hold colours) after the last line until replaced."""
        self._live = _runs(text.replace("\n", " ")) if text else []
        if not text:
            self._live_wrap = None

    def append(self, text: str) -> None:
        text = text.replace("\r\n", "\n").replace("\r", "")
        self._dirty_from = min(self._dirty_from, len(self.lines) - 1)
        for style, chunk in _runs(text):
            for n, raw in enumerate(chunk.split("\n")):
                if n:
                    self.lines.append([])
                    self._line_cache.append({})
                    self._chars = 0
                if raw:
                    self._line_cache[-1].clear()
                    part = _expand_tabs(raw, self._chars) if "\t" in raw else raw
                    self.lines[-1].append((style, part))
                    self._chars += cell_width(part)
        if len(self.lines) > MAX_LOGICAL_LINES:
            self._drop_oldest(_TRIM_BATCH)

    def _drop_oldest(self, count: int) -> None:
        self.trimmed += count
        del self.lines[:count]
        del self._line_cache[:count]
        self._forget_rows()
        for block in self._blocks:
            block.start -= count
        self._blocks = [block for block in self._blocks if block.start >= 0]

    def append_block(self, folded: str, full: str) -> None:
        """Lines that Ctrl+O switches between ``folded`` and ``full`` (each ends in a
        newline)."""
        if self.lines[-1]:
            self.append("\n")
        start = self.trimmed + len(self.lines) - 1
        self.append(full if self.expanded else folded)
        if self.lines[-1]:
            self.append("\n")
        start -= self.trimmed  # adding the block may have dropped old lines
        if start >= 0:
            self._blocks.append(_Block(start, len(self.lines) - 1 - start, folded, full))

    def toggle_blocks(self) -> bool:
        """Show every block's other form; True when anything changed."""
        self.expanded = not self.expanded
        if not self._blocks:
            return False
        shift = 0
        for block in self._blocks:
            block.start += shift
            shown = _parse_lines(block.full if self.expanded else block.folded)
            self.lines[block.start : block.start + block.count] = shown
            shift += len(shown) - block.count
            block.count = len(shown)
        self._dirty_from = min(self._dirty_from, self._blocks[0].start)
        self._open_wrap = None
        self._line_cache = [{} for _ in self.lines]
        return True

    # -- wrapping ------------------------------------------------------------------------

    def place(self, row: int) -> tuple[int, int] | None:
        """The logical line at ``row`` and the cell where that row starts in it."""
        line = bisect_right(self.offsets, row) - 1
        return (line, (row - self.offsets[line]) * self.width) if line >= 0 else None

    def row_at(self, place: tuple[int, int]) -> int | None:
        """The row that shows a :meth:`place` now."""
        line, cell = place
        if line >= len(self.offsets):
            return None
        return self.offsets[line] + min(cell // self.width, len(self._wrapped[line]) - 1)

    def sync(self, width: int) -> None:
        """Bring the rows up to date with the text, for a view ``width`` cells wide."""
        if width != self.width:
            self.width = width
            self._forget_rows()
            self._live_wrap = None
        count = len(self.lines)
        if count > 1 and not self.lines[-1]:
            count -= 1  # the empty line after a final newline is not shown
        dirty = min(self._dirty_from, len(self._wrapped), count)
        if dirty == count - 1 and len(self._wrapped) == count:
            # The common streaming case: only the open line's tail rows can change.
            self._replace_open_rows(dirty, *self._wrap_open_line(dirty, self.lines[dirty], width))
        elif dirty < count:
            self._rewrap(dirty, count, width)
        if not self.rows:
            self.rows, self.joins = [[]], [""]
        self._dirty_from = count
        self.live_rows, self.live_joins = self._wrap_live(width)

    def _forget_rows(self) -> None:
        """The rows are worked out again, from the first line."""
        self._wrapped, self.offsets, self.rows, self.joins = [], [], [], []
        self._dirty_from = 0
        self._open_wrap = None

    def _rewrap(self, first: int, count: int, width: int) -> None:
        """The rows of the logical lines ``first`` .. ``count``."""
        self.offsets.append(len(self.rows) if self.offsets else 0)  # one line past the last
        keep = self.offsets[first]
        del self.rows[keep:], self.joins[keep:], self._wrapped[first:], self.offsets[first:]
        for i in range(first, count):
            self.offsets.append(len(self.rows))
            if i < len(self.lines) - 1:
                wrapped, joins = self._wrap_complete_cached(i, width)
            else:
                wrapped, joins = self._wrap_open_line(i, self.lines[i], width)
            self._wrapped.append(wrapped)
            self.rows.extend(wrapped)
            self.joins.extend(joins)

    def _wrap_complete_cached(self, index: int, width: int) -> _WrapResult:
        """The immutable logical line's wrap at ``width``, kept for later resizes."""
        cache = self._line_cache[index]
        found = cache.get(width)
        if found is not None:
            cache[width] = cache.pop(width)  # most recently used
            return found
        if len(cache) >= 2:
            cache.pop(next(iter(cache)))  # keep memory bounded, not the width in use
        result = _wrap_complete_detailed(self.lines[index], width)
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
        old = self._wrapped[index]
        start = self.offsets[index]
        common = 0
        while common < min(len(old), len(wrapped)) and old[common] == wrapped[common]:
            common += 1
        self.rows[start + common : start + len(old)] = wrapped[common:]
        self.joins[start + common : start + len(old)] = joins[common:]
        self._wrapped[index] = wrapped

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
