"""Cut text that is wider than a row."""

from __future__ import annotations

import re
from typing import NamedTuple

from karox6.tui_text import cell_width, narrow

_BREAK_AFTER = "-/\\"


class _Piece(NamedTuple):
    style: str
    text: str
    width: int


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


Run = tuple[str, str]  # (style, text); the style is opaque to the wrapper
_TOKEN = re.compile(r"\s+|\S+")
_MARKER_ONLY = re.compile(r"\s*(?:[-*+•](?:\s+\[[ xX]\])?|\d{1,3}[.)]|(?:[│|>]\s*)+)\s*")


def _marker_only(text: str) -> bool:
    return bool(text.strip() and _MARKER_ONLY.fullmatch(text))


def continuation_fits(width: int, indent_width: int) -> bool:
    """Whether an indent still leaves room for one wide (two-cell) character."""
    return indent_width <= max(width - 2, 0)


def extend(line: list[Run], style: str, text: str) -> None:
    """Add text to a line; the same style as before makes the last run longer."""
    if not text:
        return
    if line and line[-1][0] == style:
        line[-1] = (style, line[-1][1] + text)
    else:
        line.append((style, text))
