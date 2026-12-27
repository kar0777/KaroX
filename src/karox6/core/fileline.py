"""A line ``[[file:PATH]]`` in a reply stands for the text of that file.

Asked for "only the complete file" as the answer, a model writes the file, tries it out and
then writes the same thousands of tokens again. With this line KaroX puts the text there:
no second writing, and nothing changes on the way."""

from __future__ import annotations

import re
from collections.abc import Callable

START = "[[file:"
_MARK = r"\[\[file:([^\[\]\r\n]+)\]\]"
_INLINE = re.compile(_MARK)
_LINE = re.compile(rf"^[ \t]*{_MARK}[ \t]*$|{_MARK}", re.MULTILINE)
# the end of a text that may be the start of a mark
_OPEN = re.compile(r"\[(?:\[(?:f(?:i(?:l(?:e(?::[^\[\]\r\n]*\]?)?)?)?)?)?)?$")

# Said with the task and not only when the file is written: by the end of a long session
# the model had forgotten a hint that came 80 messages earlier.
RULE = (
    "When the user asked for the full text of a file you wrote as the answer, put "
    "[[file:PATH]] in it on a line of its own (inside the code block, if one is asked for): "
    "KaroX puts the text of the file there. Do not write the file out a second time. In every "
    "other answer name a file by its path alone."
)


def hint(path: str) -> str:
    return (
        f" If the user wants the text of this file in your reply, put {START}{path}]] there on "
        "a line of its own: they get the full text in its place, do not write it out again."
    )


class FileLines:
    """``read`` gives the text of a path, or None when the line is to stay as it is."""

    def __init__(self, read: Callable[[str], str | None]) -> None:
        self._read = read
        self._held = ""  # a line that may still become a file line
        self._given = False  # the start of the current line is out already

    def expand(self, text: str) -> str:
        return self._fill(_LINE, text)

    def _fill(self, marks: re.Pattern[str], text: str) -> str:
        def put(match: re.Match[str]) -> str:
            name = match[match.lastindex or 0].strip()
            found = self._read(name)
            if found is None:
                return match[0]
            # among other words the mark only names the file
            alone = marks is _LINE and match.lastindex == 1
            return found.rstrip("\r\n") if alone else name

        return marks.sub(put, text) if START in text else text

    def feed(self, piece: str) -> str:
        """The next streamed piece as the user is to see it; only what may be a mark
        waits for its end."""
        out = []
        for part in re.findall(r"[^\n]*\n|[^\n]+", piece):
            self._held += part
            start = self._held.lstrip(" \t")
            if part.endswith("\n"):
                out.append(self.flush())
            elif self._given or not (start.startswith(START) or START.startswith(start)):
                open_ = _OPEN.search(self._held)
                end = open_.start() if open_ else len(self._held)
                ready, self._held = self._held[:end], self._held[end:]
                out.append(self._fill(_INLINE, ready))
                self._given = True
        return "".join(out)

    def flush(self) -> str:
        """What was held back: the reply, or its line, has ended."""
        held, given = self._held, self._given
        self._held, self._given = "", False
        return self._fill(_INLINE if given else _LINE, held)
