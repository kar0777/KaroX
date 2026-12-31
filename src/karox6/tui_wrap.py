"""Word-aware wrapping of terminal text.

The wrapper works on styled runs but only looks at printable text and terminal cell
widths. Whitespace is the preferred break point; a word is cut only when it cannot fit
on a fresh line, and then hyphens and slashes are preferred over cutting inside a name.
``WordWrapper`` can also consume a line incrementally: completed words are stable, while
the word still being streamed is placed only in snapshots until more text arrives.
"""

from __future__ import annotations

import re

from karox6.tui_pieces import _BREAK_AFTER, _TOKEN, Run, _marker_only, extend
from karox6.tui_text import cell_width, narrow
from karox6.tui_word_wrapper import WordWrapper

_QUOTE_PREFIX = re.compile(r"^((?:\s*[│|>]\s+)+)")
_BULLET_PREFIX = re.compile(r"^(\s*[-*+•]\s+(?:\[[ xX]\]\s+)?)")
_NUMBERED_PREFIX = re.compile(r"^(\s*\d{1,3}[.)]\s+)")
_LEADING_SPACE = re.compile(r"^\s+")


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


def _merged_runs(runs: list[Run]) -> list[Run]:
    out: list[Run] = []
    for style, text in runs:
        extend(out, style, text)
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
        return _marker_only(rows[-1])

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
    runs: list[Run], width: int, continuation: str = "", indent_runs: list[Run] | None = None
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
    runs: list[Run], width: int, continuation: str = "", indent_runs: list[Run] | None = None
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
