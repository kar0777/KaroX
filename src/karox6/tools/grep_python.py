"""The same search without ripgrep."""

from __future__ import annotations

import re
import stat
import time
from collections.abc import Iterable, Iterator
from pathlib import Path

from karox6.tools.globs import _list_files, glob_regex
from karox6.tools.ripgrep import GREP_TIMEOUT_S, Hit, _cut_line

_MATCH_LINE_CHARS = 5000  # Python fallback: longer lines are matched on this prefix

_MAX_FILE_BYTES = 4 * 1024 * 1024  # Python fallback: a larger file is read line by line
_MAX_PY_HITS = 50_000  # and no more matches than this are kept


def _grep_py(
    root: Path, regex: re.Pattern[str], include: str | None, mode: str = "content"
) -> tuple[list[Hit], bool, list[str]]:
    """The matches, whether they are all, and the files that were not read to their end."""
    if root.is_file():
        files, base = [root.name], root.parent
    else:
        files, base = _list_files(root), root
    inc = glob_regex(include) if include else None
    # The whole-file prefilter must read ^ and $ per line, as the line search (and rg) do:
    # without MULTILINE, "^def x" matched only on a file's first line.
    whole = re.compile(regex.pattern, regex.flags | re.MULTILINE)
    deadline = time.monotonic() + GREP_TIMEOUT_S
    hits: list[Hit] = []
    unread: list[str] = []
    for rel in files:
        if inc is not None and not inc.match(rel):
            continue
        path = base / rel
        if path.is_symlink() and not root.is_file():
            continue  # as rg does: a link may lead out of the folder that was asked for
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                continue  # a named pipe would be waited for
            large = info.st_size > _MAX_FILE_BYTES
            if time.monotonic() > deadline:
                unread.append(rel)
                continue
            data = b"" if large else path.read_bytes()
        except OSError:
            continue
        lines: Iterable[str]
        if large:
            lines = _lines_of(path, deadline, rel, unread)
        else:
            if b"\0" in data[:8000]:
                continue
            text = data.decode("utf-8", "replace").replace("\r\n", "\n")
            # Only "\n" ends a line, as in rg and read (splitlines also splits on \f, \x1c...).
            lines = text.split("\n")
            if any(len(line) > _MATCH_LINE_CHARS for line in lines):
                # Python's regex engine backtracks: ".*name" on a megabyte-long minified line
                # is quadratic and would hang the tool. Long lines are searched in their
                # first _MATCH_LINE_CHARS characters only (rg, when installed, has no limit).
                lines = [line[:_MATCH_LINE_CHARS] for line in lines]
                text = "\n".join(lines)
            if not whole.search(text):
                continue
            if lines and lines[-1] == "":
                lines.pop()
        for number, line in enumerate(lines, 1):
            if match := regex.search(line):
                shown = _cut_line(line, match.start() + 1) if mode == "content" else ""
                hits.append((rel, number, shown))
                if mode == "files":
                    break
                if mode == "content" and len(hits) > _MAX_PY_HITS:
                    return hits, False, unread
    return hits, True, unread


def _lines_of(path: Path, deadline: float, rel: str, unread: list[str]) -> Iterator[str]:
    """The lines of a large file, one at a time, each cut to what is searched of it."""
    try:
        with path.open("rb") as file:
            if b"\0" in file.read(8000):
                return
            file.seek(0)
            fresh = True  # at the beginning of a line
            while piece := file.readline(4 * _MATCH_LINE_CHARS):
                if fresh:
                    yield piece.decode("utf-8", "replace").rstrip("\r\n")[:_MATCH_LINE_CHARS]
                fresh = piece.endswith(b"\n")
                if time.monotonic() > deadline:
                    unread.append(rel)
                    return
    except OSError:
        return
