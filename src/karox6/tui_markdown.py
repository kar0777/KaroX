"""The model's answers as formatted terminal text, rendered while they stream.

Text is rendered a whole line at a time (the line is final once its newline has
arrived); the open line can be shown as it grows (:meth:`Markdown.partial`) and is
replaced by its rendering when it ends, so formatting never jumps around mid-line.
Tables are held until their last row, then drawn with aligned columns.

What it does: headings (bold, coloured, without the ``#`` marks), bullet and
numbered lists, block quotes, rules, ``inline code``, **bold**, *italic*, links, fenced
code with syntax colours (karox6.tui_highlight) and tables. The markdown signs that
carry meaning when copied (fences, ``#``) stay in the text; without colours the text is
passed through unchanged.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from karox6.tui_pieces import BREAK_AFTER, Run
from karox6.tui_text import Palette, cell_width
from karox6.tui_wrap import wrap_plain, wrap_runs

_FENCE = re.compile(r"^\s*(`{3,}(?!.*`)|~{3,})\s*(\S*)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^(\s*)([-*+])\s+(\[[ xX]\]\s+)?(.*)$")
_NUMBERED = re.compile(r"^(\s*)(\d{1,3}[.)])\s+(.*)$")
_QUOTE = re.compile(r"^\s*>\s?(.*)$")
_RULE = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
_INLINE = re.compile(
    r"(?P<code>`+)(?P<code_text>.+?)(?P=code)"
    r"|\*\*(?P<bold>[^*]+?)\*\*|__(?P<bold2>[^_]+?)__"
    r"|(?<![\w*])\*(?P<italic>[^*\s][^*]*?)\*(?![\w*])"
    r"|(?<![\w_])_(?P<italic2>[^_\s][^_]*?)_(?![\w_])"
    r"|\[(?P<link>[^\]]+)\]\((?P<url>[^)\s]+)\)"
)


class Markdown:
    def __init__(
        self, paint: Palette, glyph: dict[str, str], columns: Callable[[], int] | None = None
    ) -> None:
        self.paint = paint
        self.glyph = glyph
        self.columns = columns or (lambda: 100)
        self._open = ""  # the line still being streamed
        self._code: str | None = None  # the open fence ("```"), None outside code
        self._family: str | None = None
        self._table: list[str] = []

    # -- streaming --------------------------------------------------------------------

    def feed(self, text: str) -> str:
        """Add streamed text; returns the rendering of the lines it completed."""
        if not self.paint.enabled:
            return text  # no colours: the text as it came
        self._open += text
        if "\n" not in self._open:
            return ""
        *done, self._open = self._open.split("\n")
        return "".join(self._line(line) for line in done)

    def partial(self) -> str:
        """The open line as it stands (inline formatting only), for a live preview."""
        if not self.paint.enabled or not self._open:
            return ""
        if self._code is not None:
            return self._open
        if self._table or _TABLE_ROW.match(self._open + "|"):
            return self._open
        return self._inline(self._open)

    def flush(self) -> str:
        """The end of the answer: render what is left, close what is open."""
        if not self.paint.enabled:
            return ""
        rest = ""
        if self._open:
            rest = self._line(self._open, newline=False)
            self._open = ""
        rest += self._end_table()
        self._code = None
        self._family = None
        return rest

    # -- lines ------------------------------------------------------------------------

    def _line(self, line: str, newline: bool = True) -> str:
        end = "\n" if newline else ""
        p = self.paint
        if self._code is not None:
            fence = _FENCE.match(line)
            # "```python" inside a block is text: only bare marks close it
            if fence and fence[1].startswith(self._code) and not fence[2]:
                self._code = None
                return p("subtle", line) + end
            from karox6.tui_highlight import highlight

            return highlight(line, self._family, p) + end
        if self._table:
            if _TABLE_ROW.match(line):
                self._table.append(line)
                return ""
            return self._end_table() + self._line(line, newline)
        if _TABLE_ROW.match(line) and newline:
            self._table.append(line)
            return ""
        fence = _FENCE.match(line)
        if fence:
            from karox6.tui_highlight import language

            self._code = fence[1]
            self._family = language(fence[2])
            return p("subtle", line) + end
        heading = _HEADING.match(line)
        if heading:
            marks = heading.group(1)
            role = "heading" if len(marks) <= 2 else "bold"
            return self._inline(heading.group(2), role) + end
        if _RULE.match(line):
            return p.frame("─" * max(min(self.columns() - 1, 72), 3)) + end
        bullet = _BULLET.match(line)
        if bullet:
            indent, _mark, task, text = bullet.groups()
            box = ""
            if task:
                done = task.strip().lower() == "[x]"
                box = p("success" if done else "muted", task.strip()) + " "
            mark = p("accent", self.glyph.get("bullet", "-"))
            return f"{indent}{mark} {box}{self._inline(text)}{end}"
        numbered = _NUMBERED.match(line)
        if numbered:
            indent, number, text = numbered.groups()
            return f"{indent}{p('accent', number)} {self._inline(text)}{end}"
        quote = _QUOTE.match(line)
        if quote:
            bar = p.frame(self.glyph.get("pipe", "| "))
            return bar + self._inline(quote.group(1), "muted+italic") + end
        return self._inline(line) + end

    def _inline(self, text: str, base: str = "") -> str:
        return _paint_runs(self.paint, self._inline_runs(text, base))

    def _inline_runs(self, text: str, base: str = "") -> list[Run]:
        out: list[Run] = []
        pos = 0

        def plain(chunk: str) -> None:
            if chunk:
                out.append((base, chunk))

        def join(role: str) -> str:
            return f"{base}+{role}" if base else role

        for match in _INLINE.finditer(text):
            plain(text[pos : match.start()])
            pos = match.end()
            groups = match.groupdict()
            if groups["code_text"] is not None:
                out.append((join("code"), groups["code_text"]))
            elif groups["bold"] is not None or groups["bold2"] is not None:
                out.append((join("bold"), groups["bold"] or groups["bold2"]))
            elif groups["italic"] is not None or groups["italic2"] is not None:
                out.append((join("italic"), groups["italic"] or groups["italic2"]))
            elif groups["link"] is not None:
                out.append((join("accent"), groups["link"]))
                if groups["url"] != groups["link"]:
                    out.append(("muted", f" ({groups['url']})"))
        plain(text[pos:])
        return out

    # -- tables -----------------------------------------------------------------------

    def _end_table(self) -> str:
        rows, self._table = self._table, []
        if not rows:
            return ""
        if len(rows) < 2 or not _TABLE_RULE.match(rows[1]):
            return "".join(self._inline(row) + "\n" for row in rows)
        aligns = [_align(cell) for cell in _cells(rows[1])]
        body = [_cells(row) for row in [rows[0], *rows[2:]]]
        count = max(len(r) for r in body)
        cells: list[list[list[Run]]] = [
            [self._inline_runs(c) for c in r] + [[] for _ in range(count - len(r))] for r in body
        ]
        aligns += ["<"] * (count - len(aligns))

        limit = max(self.columns() - 1, 1)
        room = limit - 3 * (count - 1)
        widths = _column_widths(cells, room)
        if widths is None:
            return self._stacked_table(cells, limit)
        return self._draw_table(cells, widths, aligns)

    def _draw_table(
        self, cells: list[list[list[Run]]], widths: list[int], aligns: list[str]
    ) -> str:
        p = self.paint
        sep = p("subtle", " │ ")
        out: list[str] = []
        wrapped = [
            [_table_cell_lines(cell, widths[i]) for i, cell in enumerate(row)] for row in cells
        ]
        for n, row in enumerate(wrapped):
            height = max(len(cell) for cell in row)
            for line_no in range(height):
                parts = []
                for i, cell in enumerate(row):
                    shown = cell[line_no] if line_no < len(cell) else []
                    pad = max(widths[i] - _runs_width(shown), 0)
                    if aligns[i] == ">":
                        padded = _pad_runs(shown, pad, 0)
                    elif aligns[i] == "^":
                        padded = _pad_runs(shown, pad // 2, pad - pad // 2)
                    else:
                        padded = _pad_runs(shown, 0, pad)
                    parts.append(_paint_runs(p, padded, "bold" if n == 0 else ""))
                out.append(sep.join(parts).rstrip() + "\n")
            if n == 0:
                out.append(p.frame("─┼─".join("─" * w for w in widths)) + "\n")
        return "".join(out)

    def _stacked_table(self, cells: list[list[list[Run]]], width: int) -> str:
        """A narrow table as one ``key: value`` group per row, with nothing left out."""
        headers = [_runs_text(cell).strip() or f"column {i + 1}" for i, cell in enumerate(cells[0])]
        records = cells[1:]
        if not records:
            return "".join(line + "\n" for key in headers for line in wrap_plain(key, width, ""))
        out: list[str] = []
        for row_no, row in enumerate(records):
            if row_no:
                out.append("\n")
            for i, cell in enumerate(row):
                key = headers[i]
                value = _runs_text(cell).strip()
                text = f"{key}: {value}" if value else f"{key}:"
                out.extend(line + "\n" for line in wrap_plain(text, width, "  "))
        return "".join(out)


def _column_widths(cells: list[list[list[Run]]], room: int) -> list[int] | None:
    count = len(cells[0])
    widths = [max(1, *(_runs_width(r[i]) for r in cells)) for i in range(count)]
    minimum = [max(1, *(_minimum_width(_runs_text(r[i])) for r in cells)) for i in range(count)]
    if sum(minimum) > room:
        return None
    while sum(widths) > room:
        movable = [i for i in range(count) if widths[i] > minimum[i]]
        if not movable:
            return None
        widest = max(movable, key=lambda i: widths[i])
        widths[widest] -= 1
    return widths


def _cells(row: str) -> list[str]:
    text = row.strip()
    text = text[1:] if text.startswith("|") else text
    text = text[:-1] if text.endswith("|") and not text.endswith("\\|") else text
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", text)]


def _align(cell: str) -> str:
    cell = cell.strip()
    if cell.startswith(":") and cell.endswith(":"):
        return "^"
    return ">" if cell.endswith(":") else "<"


def _runs_text(runs: list[Run]) -> str:
    return "".join(text for _style, text in runs)


def _runs_width(runs: list[Run]) -> int:
    return sum(cell_width(text) for _style, text in runs)


def _paint_runs(paint: Palette, runs: list[Run], base: str = "") -> str:
    out: list[str] = []
    for style, text in runs:
        role = "+".join(part for part in (base, style) if part)
        out.append(paint(role, text) if role else text)
    return "".join(out)


def _pad_runs(runs: list[Run], left: int, right: int) -> list[Run]:
    out: list[Run] = []
    if left:
        out.append(("", " " * left))
    out.extend(runs)
    if right:
        out.append(("", " " * right))
    return out


def _minimum_width(text: str) -> int:
    """The width one word of ``text`` needs even in the tightest column."""
    best = 0
    for word in text.split():
        start = 0
        for index, char in enumerate(word):
            if char in BREAK_AFTER:
                best = max(best, cell_width(word[start : index + 1]))
                start = index + 1
        best = max(best, cell_width(word[start:]))
    return best


def _table_cell_lines(cell: list[Run], width: int) -> list[list[Run]]:
    if _runs_width(cell) <= width:
        return [cell]
    return wrap_runs(cell, width, "")
