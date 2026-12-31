"""Terminal text as styled runs, and how a long line of them wraps."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import cast

from prompt_toolkit.formatted_text import ANSI, StyleAndTextTuples
from prompt_toolkit.utils import get_cwidth

from karox6.tui_pieces import continuation_fits, extend
from karox6.tui_text import DECO_END, DECO_START, cell_width
from karox6.tui_theme import xterm_hex
from karox6.tui_wrap import continuation_indent, wrap_runs_detailed

_TAB = 4
Run = tuple[str, str]  # (prompt_toolkit style, text without control characters)
StyleKey = tuple[tuple[str, int], ...]
WrapResult = tuple[list[StyleAndTextTuples], list[str]]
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


def text_runs(text: str) -> list[Run]:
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


@dataclass(slots=True)
class _SgrStyle:
    color: str = ""
    background: str = ""
    flags: list[str] = field(default_factory=list)

    def name(self) -> str:
        return " ".join(x for x in (self.color, self.background, *self.flags) if x)

    def apply(self, codes: list[int]) -> bool:
        """False leaves the whole text to the full ANSI parser."""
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
                    return False
                if code == 38:
                    self.color = value
                else:
                    self.background = f"bg:{value}"
                continue
            if not self._basic(code):
                return False
            i += 1
        return True

    def _basic(self, code: int) -> bool:
        if code == 0:
            self.color, self.background = "", ""
            self.flags.clear()
        elif code in _FG:
            self.color = _FG[code]
        elif code == 39:
            self.color = ""
        elif code == 49:
            self.background = ""
        elif code in _FLAGS:
            if _FLAGS[code] not in self.flags:
                self.flags.append(_FLAGS[code])
        elif code in _FLAG_OFF:
            self.flags = [f for f in self.flags if f not in _FLAG_OFF[code]]
        else:  # other backgrounds and rarer codes: the full parser knows them
            return False
        return True


def _sgr_runs(text: str) -> list[Run]:
    """``text`` (plain, or with SGR colour codes) as styled runs. The codes the chat itself
    writes are read here directly (a run per colour change, not a fragment per character);
    anything richer goes through prompt_toolkit's ANSI parser."""
    if "\x1b" not in text:
        return [("", text)] if text else []
    out: list[Run] = []
    style = _SgrStyle()
    pos = 0
    for match in _SGR.finditer(text):
        if match.start() > pos:
            out.append((style.name(), text[pos : match.start()]))
        pos = match.end()
        codes = [int(raw or 0) for raw in (match.group(1) or "0").split(";")]
        if not style.apply(codes):
            return _merge(list(ANSI(text).__pt_formatted_text__()))
    if "\x1b" in text[pos:]:  # some other escape sequence
        return _merge(list(ANSI(text).__pt_formatted_text__()))
    if pos < len(text):
        out.append((style.name(), text[pos:]))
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


def slice_runs(runs: list[Run], start: int, end: int) -> list[Run]:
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
            extend(out, style, text[left:right])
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


def runs_style_key(runs: list[Run], limit: int) -> StyleKey:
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
            extend(out, _deco_style(style), " " * take)
            left -= take
    if left:
        extend(out, DECO, " " * left)
    return out


def continuation_for(runs: list[Run], width: int) -> tuple[str, list[Run]]:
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
        return indent, _deco_runs(slice_runs(runs, 0, len(indent)))
    return indent, _space_prefix(runs, len(indent))


def wrap_complete_detailed(runs: list[Run], width: int) -> WrapResult:
    indent, indent_runs = continuation_for(runs, width)
    rows, joins = wrap_runs_detailed(runs, width, indent, indent_runs)
    return cast(list[StyleAndTextTuples], rows), joins


def _wrap_complete(runs: list[Run], width: int) -> list[StyleAndTextTuples]:
    return wrap_complete_detailed(runs, width)[0]


def parse_lines(text: str) -> list[list[Run]]:
    """``text`` (ending in a newline) as logical lines of styled runs."""
    lines: list[list[Run]] = [[]]
    chars = 0
    for style, chunk in text_runs(text.replace("\r\n", "\n").replace("\r", "")):
        for n, raw in enumerate(chunk.split("\n")):
            if n:
                lines.append([])
                chars = 0
            if raw:
                part = expand_tabs(raw, chars) if "\t" in raw else raw
                lines[-1].append((style, part))
                chars += cell_width(part)
    if not lines[-1]:
        lines.pop()
    return lines


def expand_tabs(text: str, start: int) -> str:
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
