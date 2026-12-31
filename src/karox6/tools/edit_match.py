"""Find the text an edit means, also when it is quoted a little wrong."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

_LINE_PREFIX = re.compile(r"^\s*\d+: ?")
_PUNCT = {
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u00a0": " ",
    "\u2009": " ",
    "\u202f": " ",
}


def apply_edit(text: str, old: str, new: str, replace_all: bool) -> tuple[str, int, str] | str:
    """Return (new text, replacements, how) or an error message (``{path}`` placeholder)."""
    count = text.count(old)
    if count == 1 or (count > 1 and replace_all):
        return text.replace(old, new), count, "exactly"
    if count > 1:
        lines = _match_lines(text, old)
        where = ", ".join(str(n) for n in lines[:8])
        return (
            f"old_string matches {count} places in {{path}} (starting at lines {where}). "
            "Include more surrounding lines to make it unique, or set replace_all."
        )
    for how, attempt in _FALLBACKS:
        done = attempt(text, old, new)
        if done is not None:
            return done, 1, how
    return _not_found(text, old)


def _match_lines(text: str, needle: str) -> list[int]:
    out: list[int] = []
    start, line, counted = 0, 1, 0
    while True:
        idx = text.find(needle, start)
        if idx < 0:
            return out
        line += text.count("\n", counted, idx)
        counted = idx
        out.append(line)
        start = idx + 1


def _strip_line_numbers(text: str, old: str, new: str) -> str | None:
    old_lines = old.split("\n")
    if not all(_LINE_PREFIX.match(line) for line in old_lines if line.strip()):
        return None
    old2 = "\n".join(_LINE_PREFIX.sub("", line, count=1) for line in old_lines)
    new_lines = new.split("\n")
    if all(_LINE_PREFIX.match(line) for line in new_lines if line.strip()):
        new = "\n".join(_LINE_PREFIX.sub("", line, count=1) for line in new_lines)
    if text.count(old2) == 1:
        return text.replace(old2, new)
    return None


@dataclass(slots=True)
class _Block:
    """The one place in the file that equals old_string's lines under a looser key."""

    file: list[str]
    start: int
    old: list[str]
    new: list[str]

    @property
    def found(self) -> list[str]:
        return self.file[self.start : self.start + len(self.old)]

    def replaced(self) -> str:
        end = self.start + len(self.old)
        return "\n".join(self.file[: self.start] + self.new + self.file[end:])


def _block(text: str, old: str, new: str, key: Callable[[str], str]) -> _Block | None:
    if not old.strip():
        return None
    file, old_lines, new_lines = text.split("\n"), old.split("\n"), new.split("\n")
    if old_lines[-1] == "":  # old_string ends with a newline: not a line of its own
        old_lines.pop()
        if len(new_lines) > 1 and new_lines[-1] == "":
            new_lines.pop()
    starts = _starts(file, old_lines, key)
    if not starts:
        # Blank lines around the text may be the model's own: they count on neither side.
        for edge in (0, -1):
            while not old_lines[edge].strip():
                old_lines.pop(edge)
                if len(new_lines) > 1 and not new_lines[edge].strip():
                    new_lines.pop(edge)
        starts = _starts(file, old_lines, key)
    return _Block(file, starts[0], old_lines, new_lines) if len(starts) == 1 else None


def _starts(file: list[str], old: list[str], key: Callable[[str], str]) -> list[int]:
    have, want = [key(line) for line in file], [key(line) for line in old]
    return [i for i in range(len(have) - len(want) + 1) if have[i : i + len(want)] == want]


def _trailing_ws(text: str, old: str, new: str) -> str | None:
    block = _block(text, old, new, str.rstrip)
    return None if block is None else block.replaced()


def _indentation(text: str, old: str, new: str) -> str | None:
    block = _block(text, old, new, str.strip)
    if block is None:
        return None
    shifts = set()
    for ours, theirs in zip(block.found, block.old, strict=True):
        if ours.strip():
            have, given = _indent(ours), _indent(theirs)
            if have.endswith(given):
                shifts.add((have[: len(have) - len(given)], ""))
            elif given.endswith(have):
                shifts.add(("", given[: len(given) - len(have)]))
            else:
                return None  # tabs in one, spaces in the other
    if len(shifts) != 1:
        return None  # inconsistent shift: do not guess how to re-indent new_string
    add, cut = shifts.pop()
    block.new = [
        add + line[min(len(cut), len(_indent(line))) :] if line.strip() else line
        for line in block.new
    ]
    return block.replaced()


def _indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _norm_punct(line: str) -> str:
    out = []
    for ch in line:
        if unicodedata.category(ch) == "Pd" or ch == "−":
            out.append("-")
        else:
            out.append(_PUNCT.get(ch, ch))
    return "".join(out).rstrip()


def _punctuation(text: str, old: str, new: str) -> str | None:
    block = _block(text, old, new, _norm_punct)
    return None if block is None else block.replaced()


def _not_found(text: str, old: str) -> str:
    first = next((ln.strip() for ln in old.split("\n") if ln.strip()), "")
    hint = ""
    if first:
        lines = text.split("\n")
        near = [i + 1 for i, ln in enumerate(lines) if first in ln][:5]
        if near:
            hint = (
                f" Its first line occurs at line(s) {', '.join(map(str, near))}; "
                "compare the following lines with the file."
            )
    return (
        "old_string was not found in {path}."
        + hint
        + " Read the file again and copy the exact text."
    )


_FALLBACKS: list[tuple[str, Callable[[str, str, str], str | None]]] = [
    ("after removing read line-number prefixes", _strip_line_numbers),
    ("ignoring trailing whitespace", _trailing_ws),
    ("ignoring indentation", _indentation),
    ("ignoring Unicode punctuation differences", _punctuation),
]
