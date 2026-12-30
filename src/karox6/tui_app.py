"""Full-screen terminal UI built with prompt_toolkit's Application.

Keeps ChatApp's logic untouched by implementing its injected I/O callables
(``write``, ``read_line``, ``read_answer``, ``read_secret``) and ``display_factory``
over one persistent alternate-screen ``Application``.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import re
import sys
import time
from bisect import bisect_right
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine
from contextvars import ContextVar
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, NamedTuple, cast, override

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer, ThreadedCompleter
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, has_completions, is_searching
from prompt_toolkit.formatted_text import ANSI, StyleAndTextTuples
from prompt_toolkit.history import History
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import (
    Dimension,
    Float,
    FloatContainer,
    HSplit,
    Layout,
    VSplit,
    Window,
)
from prompt_toolkit.layout.containers import ConditionalContainer
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl, UIContent, UIControl
from prompt_toolkit.layout.margins import ScrollbarMargin
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import PasswordProcessor
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import ColorDepth, Output
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import SearchToolbar

from karox6.tui import (
    _CLEAR_SCREEN,
    ChatApp,
    _PromptInterrupt,
    build_completer,
    build_history,
    pasted_line_end,
)
from karox6.tui_completion import CompletionBuffer
from karox6.tui_input import coalescing_input
from karox6.tui_paste import WARN_BYTES, PasteChunks
from karox6.tui_picker import ROWS as PICK_ROWS
from karox6.tui_picker import PickState
from karox6.tui_text import (
    DECO_END,
    DECO_START,
    StatusSnapshot,
    _git_branch,
    _glyphs,
    _plain_text,
    box_bottom,
    box_sides,
    box_top,
    cell_width,
    clip_cells,
    key_hints,
    status_bar_fragments,
)
from karox6.tui_theme import Theme, xterm_hex
from karox6.tui_wrap import WordWrapper, continuation_fits, continuation_indent, wrap_runs_detailed

if TYPE_CHECKING:
    from prompt_toolkit.key_binding.key_bindings import NotImplementedOrNone
    from prompt_toolkit.layout.containers import WindowRenderInfo
    from prompt_toolkit.layout.mouse_handlers import MouseHandlers
    from prompt_toolkit.layout.screen import Screen, WritePosition

    from karox6.splash import Splash

MAX_LOGICAL_LINES = 20_000
TYPING_PAUSE_S = 1.0  # without a key before a question takes the keyboard
_TRIM_BATCH = 2_000
_WHEEL_LINES = 3
_TAB = 4

Run = tuple[str, str]  # (prompt_toolkit style, text without control characters)
_StyleKey = tuple[tuple[str, int], ...]
_WrapResult = tuple[list[StyleAndTextTuples], list[str]]
_DIFF_SIGN = re.compile(r"^\s*[-+]\s")

_SGR = re.compile("\x1b\\[([0-9;]*)m")
_FG = {
    30: "ansiblack",
    31: "ansired",
    32: "ansigreen",
    33: "ansiyellow",
    34: "ansiblue",
    35: "ansimagenta",
    36: "ansicyan",
    37: "ansigray",
    90: "ansibrightblack",
    91: "ansibrightred",
    92: "ansibrightgreen",
    93: "ansibrightyellow",
    94: "ansibrightblue",
    95: "ansibrightmagenta",
    96: "ansibrightcyan",
    97: "ansiwhite",
}
_FLAGS = {1: "bold", 2: "dim", 3: "italic", 4: "underline", 7: "reverse"}
_FLAG_OFF = {22: ("bold", "dim"), 23: ("italic",), 24: ("underline",), 27: ("reverse",)}


_ERASE_LINE = "\x1b[K"
_FILL_MARK = "\ue000"
FILL = "class:fill"
DECO = "class:deco"  # what the app draws around the text (a quote's bar, a rule), not text


def _runs(text: str) -> list[Run]:
    """``text`` as styled runs, the stretches the chat wrapped in ``Palette.frame`` marks
    (``DECO_START`` .. ``DECO_END``) flagged ``class:deco``: copying leaves them out."""
    if DECO_START not in text:
        return _fill_runs(text)
    out: list[Run] = []
    head, *pieces = text.split(DECO_START)
    out += _fill_runs(head)
    for piece in pieces:
        inner, _, rest = piece.partition(DECO_END)
        out += [(f"{style} {DECO}".strip(), chunk) for style, chunk in _fill_runs(inner)]
        out += _fill_runs(rest)
    return out


def _fill_runs(text: str) -> list[Run]:
    """``text`` (plain, or with SGR colour codes) as styled runs. "Erase to the end of the
    line" (``ESC [ K``) after coloured text, which a terminal answers by painting the rest
    of the line in the current background, marks that run ``class:fill``: the pane pads it
    to the edge at whatever width it is drawn (tinted diff lines)."""
    if _ERASE_LINE not in text:
        return _sgr_runs(text)
    out: list[Run] = []
    for style, chunk in _sgr_runs(text.replace(_ERASE_LINE, _FILL_MARK)):
        if _FILL_MARK in chunk:
            head = chunk.replace(_FILL_MARK, "")
            if head:
                out.append((f"{style} {FILL}".strip(), head))
        else:
            out.append((style, chunk))
    return out


def _sgr_runs(text: str) -> list[Run]:
    """``text`` (plain, or with SGR colour codes) as styled runs. The codes the chat itself
    writes are read here directly (a run per colour change, not a fragment per character);
    anything richer goes through prompt_toolkit's ANSI parser."""
    if "\x1b" not in text:
        return [("", text)] if text else []
    out: list[Run] = []
    color = ""
    background = ""
    flags: list[str] = []
    pos = 0
    for match in _SGR.finditer(text):
        if match.start() > pos:
            style = " ".join(x for x in (color, background, *flags) if x)
            out.append((style, text[pos : match.start()]))
        pos = match.end()
        codes = [int(raw or 0) for raw in (match.group(1) or "0").split(";")]
        i = 0
        while i < len(codes):
            code = codes[i]
            if code in (38, 48) and i + 1 < len(codes):
                # 256 colours (5;n) and true colour (2;r;g;b), as the theme writes them
                if codes[i + 1] == 5 and i + 2 < len(codes):
                    value = _xterm_hex(codes[i + 2])
                    i += 3
                elif codes[i + 1] == 2 and i + 4 < len(codes):
                    value = "#{:02x}{:02x}{:02x}".format(*codes[i + 2 : i + 5])
                    i += 5
                else:
                    return _merge(list(ANSI(text).__pt_formatted_text__()))
                if code == 38:
                    color = value
                else:
                    background = f"bg:{value}"
                continue
            if code == 0:
                color, background, flags = "", "", []
            elif code in _FG:
                color = _FG[code]
            elif code == 39:
                color = ""
            elif code == 49:
                background = ""
            elif code in _FLAGS:
                if _FLAGS[code] not in flags:
                    flags.append(_FLAGS[code])
            elif code in _FLAG_OFF:
                flags = [f for f in flags if f not in _FLAG_OFF[code]]
            else:  # other backgrounds and rarer codes: the full parser knows them
                return _merge(list(ANSI(text).__pt_formatted_text__()))
            i += 1
    if "\x1b" in text[pos:]:  # some other escape sequence
        return _merge(list(ANSI(text).__pt_formatted_text__()))
    if pos < len(text):
        out.append((" ".join(x for x in (color, background, *flags) if x), text[pos:]))
    return out


def _xterm_hex(index: int) -> str:
    """An xterm-256 palette entry as a prompt_toolkit colour."""
    if index < 16:
        return _FG[30 + index] if index < 8 else _FG[82 + index]
    return f"#{xterm_hex(index)}"


def _merge(fragments: StyleAndTextTuples) -> list[Run]:
    """Neighbouring fragments of one style as one run (the ANSI parser yields a fragment
    per character)."""
    out: list[Run] = []
    style = ""
    chars: list[str] = []
    for item in fragments:
        if item[0] != style and chars:
            out.append((style, "".join(chars)))
            chars = []
        style = item[0]
        chars.append(item[1])
    if chars:
        out.append((style, "".join(chars)))
    return out


def _extend(line: StyleAndTextTuples, style: str, text: str) -> None:
    if not text:
        return
    if line and line[-1][0] == style:
        line[-1] = (style, line[-1][1] + text)
    else:
        line.append((style, text))


def _slice_runs(runs: list[Run], start: int, end: int) -> list[Run]:
    """The characters ``start`` .. ``end`` of concatenated runs, styles kept."""
    if end <= start:
        return []
    out: list[Run] = []
    pos = 0
    for style, text in runs:
        following = pos + len(text)
        if following > start and pos < end:
            left = max(start - pos, 0)
            right = min(end - pos, len(text))
            _extend(cast(StyleAndTextTuples, out), style, text[left:right])
        pos = following
        if pos >= end:
            break
    return out


def _plain_prefix(runs: list[Run], limit: int) -> str:
    """Up to ``limit`` characters from the start of concatenated runs."""
    out: list[str] = []
    left = limit
    for _style, text in runs:
        if left <= 0:
            break
        out.append(text[:left])
        left -= len(out[-1])
    return "".join(out)


def _runs_style_key(runs: list[Run], limit: int) -> _StyleKey:
    """Styles and lengths of the runs covering the first ``limit`` characters."""
    out: list[tuple[str, int]] = []
    left = max(limit, 0)
    for style, text in runs:
        if left <= 0:
            break
        take = min(len(text), left)
        if take:
            if out and out[-1][0] == style:
                out[-1] = (style, out[-1][1] + take)
            else:
                out.append((style, take))
            left -= take
    return tuple(out)


def _first_text_style(runs: list[Run]) -> str:
    for style, text in runs:
        for char in text:
            if not char.isspace():
                return style
    return ""


def _diff_sign_line(runs: list[Run], prefix: str) -> bool:
    """A tinted +/- line is diff content, even though +/- is also bullet punctuation."""
    if not _DIFF_SIGN.match(prefix):
        return False
    style = _first_text_style(runs)
    return "bg:" in style or FILL in style


def _deco_style(style: str) -> str:
    return style if DECO in style else f"{style} {DECO}".strip()


def _deco_runs(runs: list[Run]) -> list[Run]:
    """Runs marked as interface decoration so copying does not mistake them for text."""
    return [(_deco_style(style), text) for style, text in runs]


def _space_prefix(runs: list[Run], count: int) -> list[Run]:
    """The first ``count`` characters as spaces, keeping their original styles."""
    out: list[Run] = []
    left = max(count, 0)
    for style, text in runs:
        if left <= 0:
            break
        take = min(len(text), left)
        if take:
            _extend(cast(StyleAndTextTuples, out), _deco_style(style), " " * take)
            left -= take
    if left:
        _extend(cast(StyleAndTextTuples, out), DECO, " " * left)
    return out


def _continuation_for(runs: list[Run], width: int) -> tuple[str, list[Run]]:
    """Continuation prefix of a logical line as insertable styled runs.

    Only the first width-plus-a-marker characters can matter: a prefix wider than that is
    disabled by the wrapper anyway. Quote bars are copied with their original style;
    list indentation is inserted as decoration spaces with the line's own style.
    """
    prefix = _plain_prefix(runs, width + 12)
    if _diff_sign_line(runs, prefix):
        leading = re.match(r"^\s+", prefix)
        indent = leading.group(0) if leading else ""
    else:
        indent = continuation_indent(prefix)
    if not indent:
        return "", []
    if not continuation_fits(width, cell_width(indent)):
        return "", []
    if prefix.startswith(indent):
        return indent, _deco_runs(_slice_runs(runs, 0, len(indent)))
    return indent, _space_prefix(runs, len(indent))


def _wrap_complete_detailed(runs: list[Run], width: int) -> _WrapResult:
    indent, indent_runs = _continuation_for(runs, width)
    rows, joins = wrap_runs_detailed(runs, width, indent, indent_runs)
    return cast(list[StyleAndTextTuples], rows), joins


def _wrap_complete(runs: list[Run], width: int) -> list[StyleAndTextTuples]:
    return _wrap_complete_detailed(runs, width)[0]


def _wrap_fragments(fragments: StyleAndTextTuples, width: int) -> list[StyleAndTextTuples]:
    """Wrap formatted fragments to terminal cell ``width``, respecting words and Unicode."""
    if width <= 0:
        return [fragments]
    return _wrap_complete([(item[0], item[1]) for item in fragments], width)


def _parse_lines(text: str) -> list[list[Run]]:
    """``text`` (ending in a newline) as logical lines of styled runs."""
    lines: list[list[Run]] = [[]]
    chars = 0
    for style, chunk in _runs(text.replace("\r\n", "\n").replace("\r", "")):
        for n, raw in enumerate(chunk.split("\n")):
            if n:
                lines.append([])
                chars = 0
            if raw:
                part = _expand_tabs(raw, chars) if "\t" in raw else raw
                lines[-1].append((style, part))
                chars += cell_width(part)
    if not lines[-1]:
        lines.pop()
    return lines


def _expand_tabs(text: str, start: int) -> str:
    """Tabs as spaces up to the next multiple of four cells; ``start`` is how many
    cells the line already holds."""
    out: list[str] = []
    col = start
    for ch in text:
        if ch == "\t":
            pad = _TAB - col % _TAB
            out.append(" " * pad)
            col += pad
        else:
            out.append(ch)
            col += 1 if ch.isascii() else max(get_cwidth(ch), 0)
    return "".join(out)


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
        if _CLEAR_SCREEN in text:
            _, _, text = text.rpartition(_CLEAR_SCREEN)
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
            self._wrapped_cache = []
            self._visual_offsets = []
            self._visual_lines = []
            self._visual_joins = []
            self._dirty_from = 0
            self._open_wrap = None
            for block in self._blocks:
                block[0] -= drop
            self._blocks = [block for block in self._blocks if block[0] >= 0]
            self._reset_selection()  # line numbers moved
            self._reset_scrollbar_drag()
            if not self.follow:
                self.scroll_top = max(0, self.scroll_top - drop)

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
            self._wrapped_cache = []
            self._visual_offsets = []
            self._visual_lines = []
            self._visual_joins = []
            self._dirty_from = 0
            self._open_wrap = None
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
        if kind == MouseEventType.SCROLL_UP:
            self.scroll_by(-_WHEEL_LINES)
            return None
        if kind == MouseEventType.SCROLL_DOWN:
            self.scroll_by(_WHEEL_LINES)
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
        if kind == MouseEventType.SCROLL_UP:
            self.scroll_by(-_WHEEL_LINES)
            return None
        if kind == MouseEventType.SCROLL_DOWN:
            self.scroll_by(_WHEEL_LINES)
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
    out: StyleAndTextTuples = []
    pos = 0
    for style, text, *_rest in line:
        s = min(max(start - pos, 0), len(text))
        e = min(max(end - pos, 0), len(text))
        _extend(out, style, text[:s])
        if e > s:
            _extend(out, f"{style} class:selected".strip(), text[s:e])
        _extend(out, style, text[e:])
        pos += len(text)
    return out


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


def _windows_terminal() -> bool:
    return sys.platform == "win32"


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


# What a command writes while a turn runs, held until it is done: its lines then stay
# together however the turn streams beside it.
_command_output: ContextVar[list[str] | None] = ContextVar("karox_command_output", default=None)


class _FullScreenTurnView:
    """Lightweight TurnView binding ChatApp turns to the persistent FullScreenTui."""

    def __init__(
        self,
        ui: FullScreenTui,
        status: Callable[[], str],
        interrupt: Callable[[], None],
    ) -> None:
        self._ui = ui
        self._status = status
        self._interrupt = interrupt
        self._ticker: asyncio.Task[None] | None = None

    async def __aenter__(self) -> _FullScreenTurnView:
        self._ui._begin_turn(self._status, self._interrupt)
        self._ticker = asyncio.create_task(self._tick())
        return self

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(0.12)
            self._ui.invalidate()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._ticker is not None:
            self._ticker.cancel()
        self._ui._end_turn()
        if self._ticker is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._ticker
            self._ticker = None

    def write(self, text: str) -> None:
        self._ui.write(text)

    @contextlib.asynccontextmanager
    async def pause(self) -> AsyncIterator[None]:
        # Inline question/approval dialogs live inside the same Application.
        yield


_MENUS = {
    # theme: (menu, current item, description, current description)
    "dark": ("bg:#1f2335 fg:#c0caf5", "bold bg:#3d59a1 fg:#ffffff", "fg:#7c829c", "fg:#e0e6ff"),
    "light": ("bg:#eef1f5 fg:#24292f", "bold bg:#2563c9 fg:#ffffff", "fg:#6e7781", "fg:#ffffff"),
    "mid": ("bg:#303030 fg:#d0d0d0", "bold bg:#005f87 fg:#ffffff", "fg:#949494", "fg:#e4e4e4"),
    "ansi": (
        "bg:ansibrightblack fg:ansiwhite",
        "bold bg:ansicyan fg:ansiblack",
        "fg:ansigray",
        "fg:ansiblack",
    ),
}


def _build_style(color: bool, theme: Theme | None = None) -> Style:
    if not color:
        return Style.from_dict(
            {
                "completion-menu.completion.current": "reverse",
                "question-bar": "bold",
                "secret-bar": "bold",
                "selected": "reverse",
                "pick-current": "reverse",
                "pick-bar": "bold",
                "pick-match": "bold",
            }
        )
    theme = theme or Theme("ansi", 4)
    t = theme.pt
    menu, current, meta, meta_current = _MENUS.get(theme.name, _MENUS["mid"])
    subtle = t("subtle").replace("fg:", "bg:") if "#" in t("subtle") else "bg:ansibrightblack"
    return Style.from_dict(
        {
            "prompt": f"bold {t('accent')}",
            "prompt.more": t("muted"),
            "frame": t("subtle"),
            "question-bar": f"bold {t('warning')}",
            "question-prompt": f"bold {t('warning')}",
            "secret-bar": f"bold {t('accent')}",
            "secret-prompt": f"bold {t('accent')}",
            "completion-menu": menu,
            "completion-menu.completion": menu,
            "completion-menu.completion.current": current,
            "completion-menu.meta.completion": f"{menu} {meta}",
            "completion-menu.meta.completion.current": f"{current} {meta_current}",
            "scrollbar.background": "",
            "scrollbar.button": subtle,
            "selected": "reverse",
            "pick-bar": f"bold {t('accent')}",
            "pick-keys": t("muted"),
            "pick-prompt": f"bold {t('accent')}",
            "pick-item": "",
            "pick-current": current,
            "pick-match": "bold underline",
            "pick-mark": t("accent") if "#" not in current else "",
            "pick-dim": t("muted"),
            "pick-note": t("muted"),
        }
    )


def _line(text: Callable[[], StyleAndTextTuples]) -> Window:
    return Window(
        content=FormattedTextControl(text, show_cursor=False),
        height=1,
        wrap_lines=False,
        always_hide_cursor=True,
    )


class FullScreenTui:
    """Full-screen alternate-screen front end for :class:`karox6.tui.ChatApp`.

    Layout (top to bottom):
    1. Scrollable conversation pane (fills available height).
    2. The activity line: what the running turn does and for how long (blank between
       turns), queued messages and how far the view is scrolled up.
    3. The input box (multiline prompt, inline question/approval or hidden secret) with
       the keys worth knowing set into its lower edge; a floating ``CompletionsMenu`` and
       the ``Ctrl+R`` ``SearchToolbar``.
    4. The status bar (model, project/branch, context fill, cost, turn time, approvals).
    """

    def __init__(
        self,
        *,
        workspace: Path | None = None,
        home: Path | None = None,
        history: Path | History | None = None,
        color: bool = True,
        encoding: str | None = None,
        completer: Completer | None = None,
        complete_in_thread: bool = True,
        skills: bool = True,
        input: Input | None = None,
        output: Output | None = None,
        model: str = "",
        approval_mode: str = "ask",
        splash: Splash | None = None,
        theme: Theme | None = None,
        legacy_glyphs: bool = False,
        copy_to_clipboard: Callable[[str], str] | None = None,
    ) -> None:
        self._workspace = (workspace or Path.cwd()).resolve()
        self._home = home
        self._color = color
        self._theme = theme if theme is not None else Theme("ansi", 4 if color else 0)
        self._glyph = _glyphs(encoding or getattr(sys.stdout, "encoding", None), legacy_glyphs)
        self._fallback_model = model
        self._fallback_approval = approval_mode
        self._fallback_branch = _git_branch(self._workspace)
        self._chat_app: ChatApp | None = None

        self._mode: str = "prompt"  # "prompt" | "running" | "question" | "secret" | "pick"
        self._pick: PickState | None = None  # the list being picked from (mode "pick")
        self._pick_future: asyncio.Future[str | None] | None = None
        self._prompt_text: str = self._glyph["prompt"]
        self._more_text: str = self._glyph["more"]
        self._question_prompt: str = ""
        self._secret_prompt: str = ""
        self._turn_active: bool = False
        self._jobs_ticker: asyncio.Future[None] | None = None  # see _jobs_changed
        self._turn_status_fn: Callable[[], str] | None = None
        self._turn_interrupt_fn: Callable[[], None] | None = None

        self._read_future: asyncio.Future[str] | None = None
        self._question_future: asyncio.Future[str] | None = None
        self._closed = False  # _stop ran: reads after it get EOF, never a dead future
        # Messages sent while a turn runs, each with the pictures attached to its draft.
        self._queued_inputs: deque[tuple[str, str, list[Path]] | BaseException] = deque()
        self._copy_fn = copy_to_clipboard
        self._pastes = PasteChunks()
        self._large_ok: str | None = None  # the draft whose size the user confirmed
        # Clipboard reads (Ctrl+V, Alt+V) run one after another, each for the draft that
        # was being typed when its key was pressed and at the cursor position then.
        self._draft = 0  # changes when a draft ends: what is still on its way is dropped
        self._paste_tasks: list[asyncio.Future[None]] = []
        self._paste_slot: int | None = None  # where the next clipboard text lands
        self._enter_waiting = False  # an Enter waiting for the clipboard reads to end
        self._cr_at: tuple[int, float] | None = None  # a paste ended in CR: (cursor, time)
        self._notice: tuple[str, float] | None = None  # (text, until) on the activity line
        self._notice_timer: asyncio.TimerHandle | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._copy_tasks: set[asyncio.Task[None]] = set()  # a selection copy in flight
        self._live_commands: set[asyncio.Task[None]] = set()  # answered beside a turn

        self._transcript = _TranscriptControl()
        self._transcript.on_copy = self._copy_selection

        resolved_home = home or (history.parent if isinstance(history, Path) else None)
        base_completer = completer or build_completer(
            workspace=self._workspace, home=resolved_home, skills=skills
        )
        active_completer: Completer = (
            ThreadedCompleter(base_completer) if complete_in_thread else base_completer
        )
        self._input_buffer = CompletionBuffer(
            name="karox_input",
            history=build_history(history),
            completer=active_completer,
            complete_while_typing=True,
            multiline=True,
            on_text_changed=self._typed,
        )
        self._typed_at = 0.0
        self._answer_buffer = Buffer(name="karox_answer", multiline=False)
        self._secret_buffer = Buffer(name="karox_secret", multiline=False)
        self._pick_buffer = Buffer(
            name="karox_pick", multiline=False, on_text_changed=self._pick_filter_changed
        )
        self._search_toolbar = SearchToolbar(ignore_case=True)

        self._make_windows()

        depth = {0: ColorDepth.DEPTH_1_BIT, 4: ColorDepth.DEPTH_4_BIT, 8: ColorDepth.DEPTH_8_BIT}
        self._app: Application[None] = Application(
            layout=Layout(self._screen(), focused_element=self._input_window),
            style=_build_style(color, self._theme),
            color_depth=depth.get(self._theme.depth, ColorDepth.DEPTH_24_BIT)
            if color
            else ColorDepth.DEPTH_1_BIT,
            key_bindings=self._build_key_bindings(),
            full_screen=True,
            mouse_support=True,
            min_redraw_interval=0.02,
            terminal_size_polling_interval=0.2,
            input=input,
            output=output,
        )
        self._app.input = coalescing_input(self._app.input)
        self._app.ttimeoutlen = 0.12
        if splash is not None:
            self._adopt(splash)

        self._app_task: asyncio.Task[None] | None = None
        self._active: bool = False

    def _adopt(self, splash: Splash) -> None:
        """The start-up frame (karox6.splash) has already put the terminal into the
        alternate screen and painted what the first frame shows. Entering again would
        make some terminals save the cursor a second time (and put it back in the wrong
        place on exit), so the app's own "enter" only moves the cursor home; the first
        frame then redraws the same cells."""
        output = self._app.output
        enter = output.enter_alternate_screen

        def enter_once() -> None:
            if splash.take_over():
                output.cursor_goto(0, 0)
            else:
                enter()

        output.enter_alternate_screen = enter_once  # type: ignore[method-assign]

    # -- public properties & wiring ----------------------------------------------------

    @property
    def app(self) -> Application[None]:
        return self._app

    @property
    def transcript(self) -> _TranscriptControl:
        return self._transcript

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def input_buffer(self) -> Buffer:
        return self._input_buffer

    def attach_app(self, chat_app: ChatApp) -> None:
        self._chat_app = chat_app
        chat_app.paint.mark_frames = True  # the conversation pane copies without the frames
        chat_app.on_jobs = self._jobs_changed
        self.invalidate()

    def _jobs_changed(self) -> None:
        """Background work started or ended: keep the activity line's spinner and time
        moving while any runs (a turn has its own ticker)."""
        self.invalidate()
        if self._jobs_ticker is None and self._chat_app is not None and self._chat_app.jobs():
            self._jobs_ticker = asyncio.ensure_future(self._tick_jobs())

    async def _tick_jobs(self) -> None:
        try:
            while self._chat_app is not None and self._chat_app.jobs() and not self._closed:
                await asyncio.sleep(0.12)
                self.invalidate()
        finally:
            self._jobs_ticker = None
            self.invalidate()

    def columns(self) -> int:
        """Cells a line of the conversation can take (the scrollbar column left out)."""
        return max(self._app.output.get_size().columns - 1, 20)

    def prefill(self, text: str) -> None:
        """Put ``text`` into the input line, cursor at its end (an undone message comes
        back for editing); text the user has already typed is not replaced."""
        if not self._input_buffer.text:
            self._input_buffer.set_document(Document(text, len(text)), bypass_readonly=True)
            self.invalidate()

    def copy_to_clipboard(self, text: str) -> str:
        """How the selection and ``/copy`` copy: the injected writer, or the real
        system clipboard. This runs in a worker thread; an OSC 52 sequence is written
        to the terminal by the event loop, not from here."""
        if self._copy_fn is not None:
            return self._copy_fn(text)
        from karox6.clipboard import copy_text

        return copy_text(text, emit_osc52=self._emit_osc52)

    def _emit_osc52(self, seq: str) -> None:
        loop = self._loop
        if loop is None or loop is _running_loop():
            self._write_osc52(seq)
        else:
            with contextlib.suppress(RuntimeError):  # the loop closed: the app is gone
                loop.call_soon_threadsafe(self._write_osc52, seq)

    def _write_osc52(self, seq: str) -> None:
        self._app.output.write_raw(seq)
        self._app.output.flush()

    def invalidate(self) -> None:
        if self._app.is_running and not self._app.is_done:
            self._app.invalidate()

    def write(self, text: str) -> None:
        held = _command_output.get()
        if held is not None:
            held.append(text)
            return
        self._transcript.append(text)
        self.invalidate()

    def turn_display(
        self,
        write: Callable[[str], None],
        status: Callable[[], str],
        interrupt: Callable[[], None],
    ) -> _FullScreenTurnView:
        del write
        return _FullScreenTurnView(self, status, interrupt)

    # -- lifecycle & guaranteed terminal restore ---------------------------------------

    async def __aenter__(self) -> FullScreenTui:
        self._active = True
        self._loop = asyncio.get_running_loop()
        atexit.register(self._restore_terminal)
        try:
            self._app_task = asyncio.create_task(self._app.run_async(handle_sigint=False))
            self._app_task.add_done_callback(self._on_app_done)
            # Let the Application enter the alternate screen and draw the first frame.
            await asyncio.sleep(0)
            if self._app_task.done():
                await self._app_task
        except BaseException:
            await self._stop()
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._stop()

    async def _stop(self) -> None:
        self._closed = True  # a read arriving after this point gets EOF, not a dead future
        self._enter_waiting = False
        if self._notice_timer is not None:
            self._notice_timer.cancel()
            self._notice_timer = None
        for pending in [*self._paste_tasks, *self._copy_tasks, *self._live_commands]:
            pending.cancel()  # the clipboard thread (a daemon) is left to finish alone
        self._fail_pending(EOFError())
        try:
            task = self._app_task
            self._app_task = None
            if self._app.is_running and not self._app.is_done:
                self._app.exit()
            elif task is not None and not task.done():
                task.cancel()
            if task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
                except (asyncio.CancelledError, TimeoutError, EOFError, Exception):
                    if not task.done():
                        task.cancel()
                        with contextlib.suppress(BaseException):
                            await task
        finally:
            self._restore_terminal()

    def _restore_terminal(self) -> None:
        if not self._active:
            return
        self._active = False
        with contextlib.suppress(Exception):
            atexit.unregister(self._restore_terminal)
        with contextlib.suppress(Exception):
            self._app.renderer.reset(leave_alternate_screen=True)

    def _on_app_done(self, task: asyncio.Task[None]) -> None:
        exc: BaseException = EOFError()
        if not task.cancelled():
            err = task.exception()
            if err is not None:
                exc = err
        self._fail_pending(exc)

    def _fail_pending(self, exc: BaseException) -> None:
        for fut in (self._read_future, self._question_future, self._pick_future):
            if fut is not None and not fut.done():
                fut.set_exception(exc)

    # -- ChatApp I/O callables ---------------------------------------------------------

    async def read_line(self, prompt: str) -> str:
        if self._closed:
            raise EOFError
        self._prompt_text = prompt
        self._set_mode("prompt")
        if self._queued_inputs:
            item = self._queued_inputs.popleft()
            if isinstance(item, BaseException):
                raise item
            text, shown, images = item
            if self._chat_app is not None:
                self._chat_app.images_for_next(images)
            self._echo_user_message(shown)
            return text
        if self._app_task is not None and self._app_task.done():
            raise EOFError
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._read_future = fut
        try:
            return await fut
        finally:
            if self._read_future is fut:
                self._read_future = None

    def _typed(self, _buffer: Buffer) -> None:
        self._typed_at = time.monotonic()

    async def read_answer(self, prompt: str) -> str:
        # Someone is in the middle of a word: its last letters and Enter are no answer.
        while self._input_buffer.text and time.monotonic() - self._typed_at < TYPING_PAUSE_S:
            await asyncio.sleep(0.05)
        self._question_prompt = prompt.lstrip() or "> "
        return await self._read_modal("question", self._answer_buffer)

    async def read_secret(self, prompt: str) -> str:
        self._secret_prompt = prompt.lstrip() or "Secret: "
        return await self._read_modal("secret", self._secret_buffer)

    async def _read_modal(self, mode: str, buffer: Buffer) -> str:
        if self._closed or (self._app_task is not None and self._app_task.done()):
            raise EOFError
        buffer.reset()
        self._transcript.scroll_to_bottom()
        self._set_mode(mode)
        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._question_future = fut
        try:
            return await fut
        finally:
            if self._question_future is fut:
                self._question_future = None
            self._set_mode("running" if self._turn_active else "prompt")

    async def pick(
        self,
        title: str,
        items: list[str],
        current: str | None = None,
        *,
        allow_typed: bool = True,
        notes: dict[str, str] | None = None,
    ) -> str | None:
        """A choice from ``items`` (arrows, typing filters, Enter); None on Esc. With
        ``allow_typed``, Enter on a filter that matches nothing returns the typed text."""
        if self._closed or (self._app_task is not None and self._app_task.done()):
            raise EOFError
        self._pick = PickState(title, list(items), current, allow_typed, notes=dict(notes or {}))
        self._pick_buffer.reset()
        self._transcript.scroll_to_bottom()
        self._set_mode("pick")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str | None] = loop.create_future()
        self._pick_future = fut
        try:
            return await fut
        finally:
            if self._pick_future is fut:
                self._pick_future = None
            self._pick = None
            self._set_mode("running" if self._turn_active else "prompt")

    def _pick_filter_changed(self, buffer: Buffer) -> None:
        if self._pick is not None:
            self._pick.set_query(buffer.text)
            self.invalidate()

    def _pick_header(self) -> StyleAndTextTuples:
        if self._pick is None:
            return []
        return cast(StyleAndTextTuples, self._pick.header(self._glyph["dot"]))

    def _pick_lines(self) -> StyleAndTextTuples:
        if self._pick is None:
            return []
        pointer = self._glyph["prompt"].strip() or ">"
        mark = self._glyph.get("bullet", "*")
        return cast(StyleAndTextTuples, self._pick.lines(pointer, mark))

    def _pick_done(self, value: str | None) -> None:
        if self._pick is not None and value is not None:
            self.write(f"  {_plain_text(self._pick.title)}: {_plain_text(value)}\n")
        if self._pick_future is not None and not self._pick_future.done():
            self._pick_future.set_result(value)

    # -- turn & mode transitions -------------------------------------------------------

    def _begin_turn(self, status: Callable[[], str], interrupt: Callable[[], None]) -> None:
        self._turn_active = True
        self._turn_status_fn = status
        self._turn_interrupt_fn = interrupt
        if self._mode not in ("question", "secret", "pick"):
            self._set_mode("running")
        else:
            self.invalidate()

    def _end_turn(self) -> None:
        self._turn_active = False
        self._turn_status_fn = None
        self._turn_interrupt_fn = None
        if self._mode == "running":
            self._set_mode("prompt")
        else:
            self.invalidate()

    def _set_mode(self, mode: str) -> None:
        self._mode = mode
        target = {
            "prompt": self._input_window,
            "question": self._answer_window,
            "secret": self._secret_window,
            "pick": self._pick_window,
            "running": self._input_window,
        }[mode]
        with contextlib.suppress(ValueError):
            self._app.layout.focus(target)
        self.invalidate()

    # -- rendering helpers -------------------------------------------------------------

    def _input_line_prefix(self, line_number: int, wrap_count: int) -> StyleAndTextTuples:
        if line_number == 0 and wrap_count == 0:
            return [("class:prompt", self._prompt_text)]
        return [("class:prompt.more", self._more_text)]

    def _echo_user_message(self, text: str) -> None:
        if not text:
            return
        lines = text.split("\n")
        prefix = self._prompt_text
        more = self._more_text
        paint = self._chat_app.paint if self._chat_app is not None else None
        if self._color and paint is not None:
            # On a band of its own (dark and light themes): your messages are easy to find
            # among the answers and tool lines when scrolling back. "Erase to the end of
            # the line" paints the rest of the row in the band's colour.
            band = "+user_bg" if paint.theme.sgr("user_bg") else ""
            fill = "\x1b[K" if band else ""
            rendered = [
                paint(f"accent+bold{band}", prefix)
                + paint(f"user{band}", _plain_text(lines[0]) + fill)
            ]
            rendered.extend(
                paint(f"muted{band}", more) + paint(f"user{band}", _plain_text(line) + fill)
                for line in lines[1:]
            )
        else:
            rendered = [f"{prefix}{_plain_text(lines[0])}"]
            rendered.extend(f"{more}{_plain_text(line)}" for line in lines[1:])
        self._transcript.scroll_to_bottom()
        # A blank line before and after: the agent's answer starts apart from the question.
        self.write("\n" + "\n".join(rendered) + "\n\n")

    def _run_beside_turn(self, chat: ChatApp, line: str) -> None:
        """Answer a command that only looks or sets something, without waiting for the
        turn to end. It runs in a task, so in a context, of its own."""

        async def go() -> None:
            held: list[str] = []
            _command_output.set(held)
            try:
                await chat.command(line)
            except Exception as exc:  # said in the chat, never lost in a task
                held.append(f"{line}: {_plain_text(str(exc))}\n")
            finally:
                _command_output.set(None)
            if not self._closed:
                self._echo_user_message(line)
                self.write("".join(held) + "\n")

        task = asyncio.ensure_future(go())
        self._live_commands.add(task)
        task.add_done_callback(self._live_commands.discard)

    def write_block(self, folded: str, full: str) -> None:
        """Lines that Ctrl+O switches between their short and their full form."""
        self._transcript.append_block(folded, full)
        self.invalidate()

    def set_live(self, text: str) -> None:
        """The line of the answer still being streamed (replaced as it grows)."""
        self._transcript.set_live(text)
        self.invalidate()

    def _width(self) -> int:
        return max(self._app.output.get_size().columns, 1)

    def _roles(self, fragments: list[tuple[str, str]]) -> StyleAndTextTuples:
        """(colour roles, text) pieces as prompt_toolkit fragments of this theme."""
        if not self._color:
            return [("", text) for _, text in fragments]
        pt = self._theme.pt
        return [
            (" ".join(pt(role) for role in roles.split("+") if role), text)
            for roles, text in fragments
        ]

    def _snapshot(self) -> StatusSnapshot:
        if self._chat_app is not None:
            return self._chat_app.status_snapshot()
        return StatusSnapshot(
            model=self._fallback_model or "setup",
            workspace_name=self._workspace.name or str(self._workspace),
            branch=self._fallback_branch,
            approval_mode=self._fallback_approval,
            context_window=0,
            context_pct=0,
        )

    def _status_bar_text(self) -> StyleAndTextTuples:
        return self._roles(status_bar_fragments(self._snapshot(), self._glyph, self._width()))

    def _activity_text(self) -> StyleAndTextTuples:
        """What the turn does (spinner, phase, time, how to stop it) on the left; queued
        messages and how far the view is scrolled up on the right."""
        g = self._glyph
        dot = g["dot"]
        left: list[tuple[str, str]] = []
        if self._turn_active:
            if self._chat_app is not None:
                phase, elapsed = self._chat_app.activity()
            else:
                phase, elapsed = (self._turn_status_fn() if self._turn_status_fn else ""), 0.0
            spin = g.get("spin", "|/-\\")
            spinner = spin[int(elapsed * 10) % len(spin)]
            left = [("", " "), ("accent", spinner), ("", " ")]
            tail = [("muted", f"  {elapsed:.1f}s{dot}"), ("muted+bold", "esc"), ("muted", " stop")]
            room = self._width() - 6 - sum(cell_width(t) for _, t in tail) - 24
            left += [("", clip_cells(_plain_text(phase), max(room, 10))), *tail]
        right: list[tuple[str, str]] = []
        jobs = self._chat_app.jobs() if self._chat_app is not None else []
        if jobs:
            spin = g.get("spin", "|/-\\")
            what, elapsed = jobs[0]
            more = f" +{len(jobs) - 1}" if len(jobs) > 1 else ""
            used = sum(cell_width(t) for _, t in left) + 30  # the queue counter's room
            room = min(60, self._width() - used - 12)
            job = [
                ("accent", spin[int(elapsed * 10) % len(spin)]),
                ("", " "),
                ("", clip_cells(_plain_text(what), max(room, 12))),
                ("muted", f"{more}  {elapsed:.0f}s"),
            ]
            if self._turn_active:
                right += job  # beside the turn's own line
            else:
                left = [("", " "), *job]
        queued = sum(1 for item in self._queued_inputs if isinstance(item, tuple))
        if queued and (self._turn_active or jobs):
            if right:
                right.append(("muted", dot))
            right += [("warning", f"{queued} queued"), ("muted", " (esc clears)")]
        below = 0 if self._transcript.follow else self._transcript.lines_below
        if below > 0:
            if right:
                right.append(("muted", dot))
            right += [("warning", f"{g.get('up', '^')} {below} lines below"), ("muted", " (end)")]
        if self._notice is not None and time.monotonic() < self._notice[1]:
            if right:
                right.append(("muted", dot))
            right.append(("success", self._notice[0]))
        if right:
            used = sum(cell_width(t) for _, t in left) + sum(cell_width(t) for _, t in right)
            left.append(("", " " * max(self._width() - used - 1, 1)))
            left += right
        return self._roles(left)

    def _box_bottom_text(self) -> StyleAndTextTuples:
        return self._roles(box_bottom(self._width(), self._glyph, key_hints(self._mode)))

    def _question_banner_text(self) -> StyleAndTextTuples:
        dot = self._glyph["dot"]
        warn = self._glyph.get("warn", "!")
        if "run it?" in self._question_prompt.lower():
            return [
                (
                    "class:question-bar",
                    f" {warn} Approval required: y run{dot}n deny{dot}a always{dot}esc stop turn",
                )
            ]
        return [("class:question-bar", f" {warn} Input required: enter confirm{dot}esc cancel")]

    def _secret_banner_text(self) -> StyleAndTextTuples:
        dot = self._glyph["dot"]
        return [("class:secret-bar", f" Hidden input (not echoed): enter submit{dot}esc cancel")]

    def _attach_text(self) -> StyleAndTextTuples:
        """The pictures waiting to go with the next message, inside the input box."""
        from karox6.chat_features import picture_chip

        chat = self._chat_app
        pend = [*chat.carried_images, *chat.pending_images] if chat is not None else []
        chips = "  ".join(picture_chip(path, i + 1) for i, path in enumerate(pend))
        return self._roles([("muted", f" {chips}")])

    def _set_notice(self, text: str, seconds: float = 3.0) -> None:
        """A short message on the right of the activity line ("copied 42 chars")."""
        if self._closed:
            return
        self._notice = (text, time.monotonic() + seconds)
        if self._notice_timer is not None:
            self._notice_timer.cancel()
        with contextlib.suppress(RuntimeError):  # a loop might not be running in a test
            self._notice_timer = asyncio.get_running_loop().call_later(
                seconds + 0.05, self.invalidate
            )
        self.invalidate()

    def _copy_selection(self, text: str) -> None:
        """Drag released with text under it: put it on the clipboard off the event
        loop (a Windows clipboard call can block on another app's window)."""
        from karox6.clipboard import in_daemon_thread

        async def go() -> None:
            try:
                how = await in_daemon_thread(self.copy_to_clipboard, text)
            except Exception as exc:
                self._set_notice(f"copy failed: {exc}", 4.0)
            else:
                via = " via OSC 52" if how == "osc52" else ""
                self._set_notice(f"copied {len(text)} chars{via}")

        task = asyncio.ensure_future(go())
        self._copy_tasks.add(task)
        task.add_done_callback(self._copy_tasks.discard)

    # -- the draft and what is pasted into it -------------------------------------------

    def _end_draft(self) -> None:
        """The draft is over (sent, or cancelled with Ctrl+C): the pastes behind its
        placeholders go, and a clipboard read still on its way is dropped, so that
        neither lands in the next draft."""
        self._draft += 1
        self._pastes.clear()
        self._large_ok = None
        self._cr_at = None
        self._enter_waiting = False
        self._paste_slot = None
        for task in self._paste_tasks:
            task.cancel()
        self._paste_tasks.clear()

    def _queue_clipboard(self, job: Callable[[int], Coroutine[Any, Any, None]]) -> None:
        """Run ``job`` (it gets the draft it was asked for) after the clipboard reads
        asked before it: two quick Ctrl+V both land, in order."""
        if self._chat_app is None or self._closed:
            return
        if not self._paste_tasks:
            self._paste_slot = self._input_buffer.cursor_position
        previous = self._paste_tasks[-1] if self._paste_tasks else None
        draft = self._draft

        async def run() -> None:
            if previous is not None:
                await asyncio.wait([previous])
            if draft == self._draft:
                await job(draft)

        task = asyncio.ensure_future(run())
        self._paste_tasks.append(task)
        task.add_done_callback(self._paste_done)

    def _paste_done(self, task: asyncio.Future[None]) -> None:
        if task in self._paste_tasks:
            self._paste_tasks.remove(task)
        if not task.cancelled() and task.exception() is not None:
            self.write(f"  cannot read the clipboard: {task.exception()}\n")
        if not self._paste_tasks:
            self._paste_slot = None
            if self._enter_waiting and not self._closed:
                self._enter_waiting = False
                self._submit(None)

    def _paste_from_clipboard(self) -> None:
        """Ctrl+V, or a bracketed paste that arrived empty: text goes into the input
        like any paste; a picture attaches to the next message. The Windows Terminal
        sends nothing for an image-only clipboard, so the empty case looks there."""
        self._queue_clipboard(self._clipboard_text_or_image)

    def _attach_clipboard_image(self) -> None:
        async def job(_draft: int) -> None:
            await self._chat_app.paste_image()  # type: ignore[union-attr]

        self._queue_clipboard(job)

    async def _clipboard_text_or_image(self, draft: int) -> None:
        from karox6.clipboard import grab_text, in_daemon_thread

        text = await in_daemon_thread(grab_text)
        if draft != self._draft:
            return
        if text:
            self._insert_clipboard_text(text.replace("\r\n", "\n").replace("\r", "\n"))
            return
        chat = self._chat_app
        assert chat is not None
        await chat.paste_image()

    def _insert_clipboard_text(self, text: str) -> None:
        """Where the Ctrl+V was pressed, whatever was typed after it: the text lands
        there, behind earlier pastes of the same chain."""
        buf = self._input_buffer
        shown = self._pastes.offer(text)
        value, cursor = buf.text, buf.cursor_position
        at = min(self._paste_slot if self._paste_slot is not None else cursor, len(value))
        if at == cursor:
            buf.insert_text(shown)
        else:
            buf.save_to_undo_stack()
            after = cursor + len(shown) if cursor >= at else cursor
            buf.set_document(Document(value[:at] + shown + value[at:], after), bypass_readonly=True)
        self._paste_slot = at + len(shown)
        self.invalidate()

    def _insert_paste(self, raw: str) -> None:
        """A bracketed paste, at once and at the cursor, so what is typed around it
        stays in order. A CR LF pair cut between two pastes is still one line end."""
        buf = self._input_buffer
        now = time.monotonic()
        if raw.startswith("\n") and self._cr_at is not None:
            at, when = self._cr_at
            if at == buf.cursor_position and now - when < 0.5:
                raw = raw[1:]
        if raw:
            buf.insert_text(self._pastes.offer(raw.replace("\r\n", "\n").replace("\r", "\n")))
            self.invalidate()
        self._cr_at = (buf.cursor_position, now) if raw.endswith("\r") else None

    # -- key bindings ------------------------------------------------------------------

    def _make_windows(self) -> None:
        self._transcript_window = _TranscriptWindow(
            content=self._transcript,
            wrap_lines=False,
            get_vertical_scroll=lambda _w: self._transcript.scroll_top,
            right_margins=[_QuietScrollbar(display_arrows=False)],
            always_hide_cursor=True,
        )

        self._activity_window = _line(self._activity_text)
        self._status_window = _line(self._status_bar_text)
        self._box_top = _line(lambda: self._roles(box_top(self._width(), self._glyph)))
        self._box_bottom = _line(self._box_bottom_text)
        self._input_window = Window(
            content=BufferControl(
                buffer=self._input_buffer,
                search_buffer_control=self._search_toolbar.control,
                preview_search=True,
            ),
            height=Dimension(min=1, max=6),
            dont_extend_height=True,
            wrap_lines=True,
            get_line_prefix=self._input_line_prefix,
        )
        self._answer_window = Window(
            content=BufferControl(buffer=self._answer_buffer),
            height=1,
            wrap_lines=False,
            get_line_prefix=lambda _ln, _wc: [("class:question-prompt", self._question_prompt)],
        )
        self._secret_window = Window(
            content=BufferControl(
                buffer=self._secret_buffer,
                input_processors=[PasswordProcessor()],
            ),
            height=1,
            wrap_lines=False,
            get_line_prefix=lambda _ln, _wc: [("class:secret-prompt", self._secret_prompt)],
        )
        self._question_banner = _line(self._question_banner_text)
        self._pick_window = Window(
            content=BufferControl(buffer=self._pick_buffer),
            height=1,
            wrap_lines=False,
            get_line_prefix=lambda _ln, _wc: [("class:pick-prompt", "filter › ")],
        )
        self._pick_list = Window(
            content=FormattedTextControl(self._pick_lines, show_cursor=False),
            height=lambda: Dimension.exact(self._pick.rows() if self._pick else 1),
            wrap_lines=False,
            always_hide_cursor=True,
        )
        self._secret_banner = _line(self._secret_banner_text)
        self._attach_window = _line(self._attach_text)

    def _screen(self) -> FloatContainer:
        """The windows in their places, each shown in its modes."""
        in_input = self._in_mode("prompt", "running")
        in_question = self._in_mode("question")
        in_secret = self._in_mode("secret")
        in_pick = self._in_mode("pick")
        has_attach = Condition(
            lambda: (
                self._chat_app is not None
                and bool(self._chat_app.pending_images or self._chat_app.carried_images)
            )
        )

        inside = HSplit(
            [
                ConditionalContainer(self._input_window, filter=in_input),
                ConditionalContainer(self._answer_window, filter=in_question),
                ConditionalContainer(self._secret_window, filter=in_secret),
                ConditionalContainer(self._pick_window, filter=in_pick),
                ConditionalContainer(self._attach_window, filter=in_input & has_attach),
            ]
        )
        left, right = box_sides(self._glyph)
        box = HSplit(
            [
                self._box_top,
                VSplit(
                    [
                        Window(
                            FormattedTextControl([("class:frame", left)]),
                            width=cell_width(left),
                            dont_extend_width=True,
                        ),
                        inside,
                        Window(
                            FormattedTextControl([("class:frame", right)]),
                            width=cell_width(right),
                            dont_extend_width=True,
                        ),
                    ]
                ),
                self._box_bottom,
            ]
        )
        pick_panel = HSplit([_line(self._pick_header), self._pick_list])
        body = HSplit(
            [
                self._transcript_window,
                self._activity_window,
                ConditionalContainer(self._search_toolbar, filter=is_searching),
                ConditionalContainer(self._question_banner, filter=in_question),
                ConditionalContainer(self._secret_banner, filter=in_secret),
                ConditionalContainer(pick_panel, filter=in_pick),
                box,
                self._status_window,
            ]
        )
        return FloatContainer(
            content=body,
            floats=[
                Float(
                    xcursor=True,
                    ycursor=True,
                    attach_to_window=self._input_window,
                    content=CompletionsMenu(
                        max_height=8,
                        scroll_offset=1,
                        display_arrows=True,
                        extra_filter=self._in_mode("prompt") & ~is_searching,
                    ),
                )
            ],
        )

    def _build_key_bindings(self) -> KeyBindings:
        """The keys of every mode. Of two that match, the one added last wins."""
        keys = KeyBindings()
        self._add_scroll_keys(keys)
        self._add_turn_keys(keys)
        self._add_dialog_keys(keys)
        self._add_picker_keys(keys)
        self._add_prompt_keys(keys)
        self._add_edit_keys(keys)
        return keys

    def _in_mode(self, *modes: str) -> Condition:
        return Condition(lambda: self._mode in modes)

    def _add_scroll_keys(self, keys: KeyBindings) -> None:
        """The conversation scrolls in every mode."""

        def _end_should_scroll() -> bool:
            if self._transcript.follow:
                return False
            if self._mode == "running" and not self._input_buffer.text:
                return True
            buf = self._app.current_buffer
            return not buf.text or buf.document.is_cursor_at_the_end_of_line

        @keys.add("pageup", eager=True)
        def _page_up(event: KeyPressEvent) -> None:
            if self._transcript.scroll_page_up():
                event.app.invalidate()

        @keys.add("pagedown", eager=True)
        def _page_down(event: KeyPressEvent) -> None:
            if self._transcript.scroll_page_down():
                event.app.invalidate()

        @keys.add("c-end", eager=True)
        def _ctrl_end(event: KeyPressEvent) -> None:
            if self._transcript.scroll_to_bottom():
                event.app.invalidate()

        @keys.add("c-home", eager=True)
        def _ctrl_home(event: KeyPressEvent) -> None:
            if self._transcript.scroll_to_top():
                event.app.invalidate()

        @keys.add("c-o", eager=True)
        def _toggle_output(event: KeyPressEvent) -> None:
            self._transcript.toggle_blocks()
            event.app.invalidate()

        @keys.add("end", filter=Condition(_end_should_scroll) & ~is_searching)
        def _end_jump_bottom(event: KeyPressEvent) -> None:
            if self._transcript.scroll_to_bottom():
                event.app.invalidate()

    def _alt_key(self, event: KeyPressEvent) -> bool:
        """Alt+Enter and Alt+V arrive as Escape plus the key in one read. Where Escape
        is eager (a stop must not wait for a possible second key) a two-key binding
        would never see its second key, so the pair is recognised here."""
        pending = event.key_processor.input_queue
        if not pending or is_searching():
            return False
        if pending[0].key in (Keys.ControlM, Keys.ControlJ):
            self._input_buffer.insert_text("\n")
        elif pending[0].key == "v":
            self._attach_clipboard_image()
        else:
            return False
        pending.popleft()
        return True

    def _add_turn_keys(self, keys: KeyBindings) -> None:
        """Stopping the turn that runs."""
        in_running = self._in_mode("running")

        @keys.add("c-c", eager=True, filter=in_running)
        @keys.add("<sigint>", eager=True, filter=in_running)
        def _stop_turn(event: KeyPressEvent) -> None:
            self._queued_inputs.clear()
            if self._turn_interrupt_fn is not None:
                self._turn_interrupt_fn()
            event.app.invalidate()

        @keys.add("escape", eager=True, filter=in_running)
        def _escape_running(event: KeyPressEvent) -> None:
            if self._alt_key(event):
                return
            if self._input_buffer.complete_state is not None:
                self._input_buffer.cancel_completion()  # closes the menu, not the turn
            else:
                _stop_turn(event)

    def _add_dialog_keys(self, keys: KeyBindings) -> None:
        """A question, or a secret typed unseen."""
        in_question = self._in_mode("question")
        in_secret = self._in_mode("secret")
        in_modal = in_question | in_secret

        @keys.add("enter", filter=in_question)
        def _submit_question(event: KeyPressEvent) -> None:
            del event
            text = self._answer_buffer.text
            self._answer_buffer.reset()
            self._transcript.scroll_to_bottom()
            self.write(f"  {_plain_text(self._question_prompt)}{_plain_text(text)}\n")
            if self._question_future is not None and not self._question_future.done():
                self._question_future.set_result(text)

        @keys.add("enter", filter=in_secret)
        def _submit_secret(event: KeyPressEvent) -> None:
            del event
            text = self._secret_buffer.text
            self._secret_buffer.reset()
            if self._question_future is not None and not self._question_future.done():
                self._question_future.set_result(text)

        @keys.add("escape", eager=True, filter=in_modal)
        @keys.add("c-c", eager=True, filter=in_modal)
        @keys.add("<sigint>", eager=True, filter=in_modal)
        def _cancel_modal(event: KeyPressEvent) -> None:
            del event
            self._answer_buffer.reset()
            self._secret_buffer.reset()
            if self._question_future is not None and not self._question_future.done():
                self._question_future.set_exception(KeyboardInterrupt())

        @keys.add(
            "c-d",
            filter=in_modal & Condition(lambda: not self._app.current_buffer.text),
        )
        def _eof_modal(event: KeyPressEvent) -> None:
            del event
            if self._question_future is not None and not self._question_future.done():
                self._question_future.set_exception(EOFError())

    def _add_picker_keys(self, keys: KeyBindings) -> None:
        """The list picker."""
        in_pick = self._in_mode("pick")

        def _move(delta: int) -> Callable[[KeyPressEvent], None]:
            def handler(event: KeyPressEvent) -> None:
                del event
                if self._pick is not None:
                    self._pick.move(delta)
                    self.invalidate()

            return handler

        # eager, like the transcript's PageUp/PageDown: while picking, these move the list.
        for name, delta in (
            ("up", -1),
            ("c-p", -1),
            ("s-tab", -1),
            ("down", 1),
            ("c-n", 1),
            ("tab", 1),
            ("pageup", -PICK_ROWS),
            ("pagedown", PICK_ROWS),
        ):
            keys.add(name, eager=True, filter=in_pick)(_move(delta))

        @keys.add("enter", filter=in_pick)
        def _pick_enter(event: KeyPressEvent) -> None:
            del event
            if self._pick is not None:
                choice = self._pick.chosen()
                if choice is not None:
                    self._pick_done(choice)

        @keys.add("escape", eager=True, filter=in_pick)
        @keys.add("c-c", eager=True, filter=in_pick)
        @keys.add("<sigint>", eager=True, filter=in_pick)
        def _pick_cancel(event: KeyPressEvent) -> None:
            del event
            self._pick_done(None)

    def _add_prompt_keys(self, keys: KeyBindings) -> None:
        """The waiting prompt: exit, the queue, completions, a second line."""
        in_prompt = self._in_mode("prompt")
        completing = has_completions | Condition(lambda: self._input_buffer.completion_running)

        @keys.add("c-c", eager=True, filter=in_prompt)
        @keys.add("<sigint>", eager=True, filter=in_prompt)
        def _interrupt_prompt(event: KeyPressEvent) -> None:
            if is_searching():
                self._search_toolbar.control.buffer.reset()
                event.app.layout.focus(self._input_window)
                return
            buf = self._input_buffer
            empty = not buf.text
            buf.cancel_completion()
            buf.reset()
            self._end_draft()
            if self._chat_app is not None:
                self._chat_app.pending_images.clear()  # their chips sat in the cleared box
            exc = _PromptInterrupt(empty=empty)
            if self._read_future is not None and not self._read_future.done():
                self._read_future.set_exception(exc)
            else:
                self._queued_inputs.append(exc)

        @keys.add(
            "c-d",
            filter=in_prompt & ~is_searching & Condition(lambda: not self._input_buffer.text),
        )
        def _eof_prompt(event: KeyPressEvent) -> None:
            del event
            exc = EOFError()
            if self._read_future is not None and not self._read_future.done():
                self._read_future.set_exception(exc)
            else:
                self._queued_inputs.append(exc)

        def _queued() -> bool:
            return any(isinstance(item, tuple) for item in self._queued_inputs)

        @keys.add(
            "escape",
            eager=True,  # the command may end any moment: no wait for a second key
            filter=in_prompt & Condition(_queued) & ~completing,
        )
        def _clear_queue(event: KeyPressEvent) -> None:
            if self._alt_key(event):
                return
            # Messages typed while a command waits (a model list, the bridge): Esc
            # takes them back, as it does during a turn.
            self._queued_inputs = deque(
                item for item in self._queued_inputs if not isinstance(item, tuple)
            )
            self.invalidate()

        @keys.add("escape", filter=in_prompt & completing)
        def _cancel_completion(event: KeyPressEvent) -> None:
            del event
            self._input_buffer.cancel_completion()

        @keys.add("escape", "enter", filter=in_prompt & ~is_searching)  # running: see above
        def _alt_enter(event: KeyPressEvent) -> None:
            del event
            self._input_buffer.insert_text("\n")

        @keys.add("escape", "v", filter=in_prompt & ~is_searching)
        def _alt_v(event: KeyPressEvent) -> None:
            del event
            self._attach_clipboard_image()  # reading the clipboard must not block typing

    def _add_edit_keys(self, keys: KeyBindings) -> None:
        """Writing, which a running turn does not stop."""
        writing = self._in_mode("prompt", "running") & ~is_searching

        @keys.add(Keys.BracketedPaste, filter=writing)
        def _bracketed_paste(event: KeyPressEvent) -> None:
            if not event.data:
                # The Windows Terminal sends an empty bracketed paste when the clipboard
                # holds a picture only: Ctrl+V then means "attach it". Another terminal's
                # empty paste is just empty (and must not read a clipboard behind its
                # back, say the one of a remote session's display).
                if _windows_terminal():
                    self._paste_from_clipboard()
                return
            self._insert_paste(event.data)

        @keys.add("c-v", filter=writing)
        def _ctrl_v(event: KeyPressEvent) -> None:
            del event
            self._paste_from_clipboard()

        @keys.add("c-j", filter=writing)
        def _ctrl_j(event: KeyPressEvent) -> None:
            del event
            self._input_buffer.insert_text("\n")

        @keys.add("tab", filter=writing)
        def _tab(event: KeyPressEvent) -> None:
            del event
            buf = self._input_buffer
            if buf.complete_state:
                buf.complete_next()
            else:
                buf.start_completion(select_first=True)

        @keys.add("s-tab", filter=writing)
        def _shift_tab(event: KeyPressEvent) -> None:
            del event
            buf = self._input_buffer
            if buf.complete_state:
                buf.complete_previous()

        @keys.add("enter", filter=writing)
        def _enter(event: KeyPressEvent) -> None:
            if self._paste_tasks:
                # A clipboard read is still running: the message goes out once its
                # text (or picture) is in, not without it.
                self._enter_waiting = True
                return
            self._submit(event)

    def _submit(self, event: KeyPressEvent | None) -> None:
        """Enter: a line end inside a paste, a completion, or the message itself. The
        ``event`` is None when the Enter was waiting for a clipboard read."""
        buf = self._input_buffer
        doc = buf.document
        if doc.text_before_cursor.endswith("\\") and not doc.text_after_cursor:
            buf.delete_before_cursor(1)
            buf.insert_text("\n")
            return
        if event is not None and pasted_line_end(event):
            buf.insert_text("\n")
            return
        state = buf.complete_state
        if state is not None and state.current_completion is not None:
            buf.apply_completion(state.current_completion)
            return
        shown = buf.text
        text = self._pastes.expand(shown)  # placeholders become their payloads
        size = len(text.encode("utf-8"))
        if size > WARN_BYTES and shown != self._large_ok:
            self._large_ok = shown
            self.write(
                f"  ! this message is {size / (1024 * 1024):.1f} MB — "
                "a model sees every byte. Enter again sends it.\n"
            )
            return
        if text != shown:
            buf.set_document(Document(text, len(text)), bypass_readonly=True)
        if text.strip():
            buf.append_to_history()
        buf.cancel_completion()
        buf.reset()
        self._end_draft()
        chat = self._chat_app
        if self._turn_active and chat is not None and chat.runs_now(text):
            self._run_beside_turn(chat, text.strip())
            return
        # The draft's pictures go with this line, not with whichever is read next (a
        # second Enter can come before the chat loop has taken the first line).
        images: list[Path] = []
        if self._chat_app is not None and (self._read_future is not None or text.strip()):
            images = list(self._chat_app.pending_images)
            self._chat_app.pending_images.clear()
        if self._read_future is not None and not self._read_future.done():
            self._echo_user_message(shown)
            if self._chat_app is not None:
                self._chat_app.images_for_next(images)
            self._read_future.set_result(text)
        elif text.strip():
            self._queued_inputs.append((text, shown, images))
            self.invalidate()  # the status bar counts what is waiting
