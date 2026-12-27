"""A line ``[[file:PATH]]`` in a reply stands for the text of that file.

Asked for "only the complete file" as the answer, a model writes the file, tries it out and
then writes the same thousands of tokens again. With this line KaroX puts the text there:
no second writing, and nothing changes on the way."""

from __future__ import annotations

import re
from collections.abc import Callable

START = "[[file:"
_LINE = re.compile(r"^[ \t]*\[\[file:([^\[\]\r\n]+)\]\][ \t]*$", re.MULTILINE)

# Said with the task and not only when the file is written: by the end of a long session
# the model had forgotten a hint that came 80 messages earlier.
RULE = (
    "When the answer is to be the full text of a file you wrote, put [[file:PATH]] in it on a "
    "line of its own (inside the code block, if one is asked for): KaroX puts the text of the "
    "file there. Do not write the file out a second time."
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
        if START not in text:
            return text

        def put(match: re.Match[str]) -> str:
            found = self._read(match[1].strip())
            return match[0] if found is None else found.rstrip("\r\n")

        return _LINE.sub(put, text)

    def feed(self, piece: str) -> str:
        """The next streamed piece as the user is to see it; only what may be a file line
        waits for its end."""
        out = []
        for part in re.findall(r"[^\n]*\n|[^\n]+", piece):
            if self._given:
                out.append(part)
                self._given = not part.endswith("\n")
                continue
            self._held += part
            start = self._held.lstrip(" \t")
            if part.endswith("\n"):
                out.append(self.flush())
            elif not (start.startswith(START) or START.startswith(start)):
                out.append(self._held)
                self._held, self._given = "", True
        return "".join(out)

    def flush(self) -> str:
        """What was held back: the reply, or its line, has ended."""
        held, self._held, self._given = self._held, "", False
        return self.expand(held)
