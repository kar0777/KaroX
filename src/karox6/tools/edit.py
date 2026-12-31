"""The ``edit`` tool."""

from __future__ import annotations

import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from karox6.tools.atomic import write_atomic
from karox6.tools.base import ToolContext, ToolResult
from karox6.tools.edit_match import apply_edit
from karox6.tools.fs import display, outside_note
from karox6.tools.text_files import (
    READ_MAX_FILE_BYTES,
    code_page,
    is_binary,
    shown_text,
    too_large,
    utf16,
)

SNIPPET_CONTEXT = 3
SNIPPET_MAX_LINES = 30


class EditTool:
    name = "edit"
    description = (
        "Edit an existing UTF-8 text file by replacing literal text. `old_string` must match "
        "exactly one place in the file (include enough surrounding lines to make it unique) "
        "unless `replace_all` is true; do not include the `N: ` line-number prefixes shown by "
        "read."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "Path to the file."},
            "old_string": {"type": "string", "description": "Exact text to replace."},
            "new_string": {"type": "string", "description": "Replacement text."},
            "replace_all": {"type": "boolean", "description": "Replace every occurrence."},
        },
        "required": ["file_path", "old_string", "new_string"],
    }
    read_only = False

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        path = ctx.resolve(str(args.get("file_path") or args.get("path") or ""))
        shown = display(path, ctx)
        old = str(args["old_string"])
        new = str(args["new_string"])
        if error := _invalid_edit(path, shown, old, new):
            return error
        unsure = _freshness(path, ctx)
        source = _read_source(path, shown)
        if isinstance(source, ToolResult):
            return source
        raw = source.raw
        crlfs = raw.count("\r\n")
        mixed = 0 < crlfs < raw.count("\n")
        crlf = crlfs > 0 and not mixed
        old_n = old.replace("\r\n", "\n")
        new_n = new.replace("\r\n", "\n")
        replace_all = bool(args.get("replace_all"))

        text = raw.replace("\r\n", "\n")
        result = apply_edit(text, old_n, new_n, replace_all)
        if isinstance(result, str):
            return ToolResult(f"Error: {result.replace('{path}', shown)}", is_error=True)
        updated, count, how = result
        if unsure and how != "exactly":
            return ToolResult(
                f"Error: old_string matches {shown} only approximately ({how}) and the file "
                f"{unsure}. Read it, then retry.",
                is_error=True,
            )
        if unsure and count != 1:
            return ToolResult(
                f"Error: replace_all would change {count} places in {shown}, which "
                f"{unsure}. Read it, then retry.",
                is_error=True,
            )
        if crlf:
            updated = updated.replace("\n", "\r\n")
        elif mixed:  # lines outside the edit keep their own endings
            exact = (old_n, new_n) if how == "exactly" else None
            updated = _own_endings(raw, text, updated, exact)
        if error := source.write(updated):
            return error
        ctx.files.record_write(path, observe=not unsure)
        return source.result(ctx, text, old_n, (updated, count, how))


def _freshness(path: Path, ctx: ToolContext) -> str:
    # An exact, unique old_string proves the agent knows the text it replaces, even if
    # it saw the file only through shell output or the file changed since its last
    # read (its own shell command, a formatter). Only a fuzzy match needs a fresh read.
    if not ctx.files.seen(path):
        return "has not been read in this session"
    if ctx.files.check_fresh(path):
        return "changed on disk since it was last read"
    return ""


def _invalid_edit(path: Path, shown: str, old: str, new: str) -> ToolResult | None:
    if not path.exists():
        hint = " Use write to create a new file." if old == "" else ""
        return ToolResult(f"Error: {shown} does not exist.{hint}", is_error=True)
    if old == new:
        return ToolResult("Error: old_string and new_string are identical.", is_error=True)
    if old == "":
        return ToolResult(
            "Error: old_string is empty. Quote the text to replace, or use write.", is_error=True
        )
    return None


@dataclass(slots=True)
class _Source:
    path: Path
    shown: str
    raw: str
    bom: bytes
    codec: str | None
    errors: str

    def write(self, updated: str) -> ToolResult | None:
        try:
            payload = self.bom + updated.encode(self.codec or "utf-8", self.errors)
        except UnicodeEncodeError as exc:
            return ToolResult(
                f"Error: {self.shown} is in {self.codec}, which cannot hold "
                f"{exc.object[exc.start]!r}. "
                "Use other characters, or convert the file to UTF-8 first.",
                is_error=True,
            )
        try:
            write_atomic(self.path, payload)
        except OSError as exc:
            return ToolResult(f"Error: cannot write {self.shown}: {exc}", is_error=True)
        return None

    def result(
        self, ctx: ToolContext, text: str, old_n: str, change: tuple[str, int, str]
    ) -> ToolResult:
        updated, count, how = change
        note = f" (matched {how})" if how != "exactly" else ""
        plural = "s" if count != 1 else ""
        snippet = (
            shown_text(changed_snippet(text, updated.replace("\r\n", "\n"))) if count == 1 else ""
        )
        meta: dict[str, Any] = {"path": str(self.path), "match": how}
        if count == 1 and how == "exactly":
            # 1-based line where the replaced text began (the chat numbers its preview)
            meta["line"] = text.count("\n", 0, text.find(old_n)) + 1
        return ToolResult(
            f"Edited {self.shown}: replaced {count} occurrence{plural}{note}."
            f"{outside_note(ctx, self.path)}{snippet}",
            meta=meta,
        )


def _read_source(path: Path, shown: str) -> _Source | ToolResult:
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):  # reading a FIFO would wait for ever
            return ToolResult(f"Error: {shown} is not a regular file.", is_error=True)
        if info.st_size > READ_MAX_FILE_BYTES:
            return too_large(shown, info.st_size)
        data = path.read_bytes()
    except OSError as exc:
        return ToolResult(f"Error: cannot read {shown}: {exc}", is_error=True)
    codec = utf16(data)
    if codec is None and is_binary(data):
        return ToolResult(f"Error: {shown} is a binary file.", is_error=True)
    bom = data[:2] if codec else b"\xef\xbb\xbf" if data[:3] == b"\xef\xbb\xbf" else b""
    # surrogateescape keeps bytes that are not UTF-8 (a Latin-1 fixture) as they were
    # instead of turning them into U+FFFD on write.
    codec = codec or (None if bom else code_page(data))
    errors = "strict" if codec else "surrogateescape"
    raw = data[len(bom) :].decode(codec or "utf-8", errors)
    return _Source(path, shown, raw, bom, codec, errors)


def changed_snippet(before: str, after: str) -> str:
    """The edited region of ``after`` with a few lines around it, numbered as read shows
    them, so the model sees the result and the new line numbers without re-reading."""
    if before == after:
        return ""
    limit = min(len(before), len(after))
    head = 0
    while head < limit and before[head] == after[head]:
        head += 1
    tail = 0
    while tail < limit - head and before[-1 - tail] == after[-1 - tail]:
        tail += 1
    lines = after.split("\n")
    if len(lines) > 1 and lines[-1] == "":
        lines.pop()  # the final newline does not start a line
    first = after.count("\n", 0, head)  # 0-based line of the first changed char
    # the last changed character (a changed region may end with its own newline)
    last = min(after.count("\n", 0, max(len(after) - tail - 1, head)), len(lines) - 1)
    first = min(first, last)
    start = max(first - SNIPPET_CONTEXT, 0)
    end = min(last + SNIPPET_CONTEXT, len(lines) - 1)
    shown = range(start, min(end, start + SNIPPET_MAX_LINES - 1) + 1)
    body = "\n".join(f"{n + 1}: {lines[n]}" for n in shown)
    more = "\n..." if end > shown[-1] else ""
    return f"\nThe edited region now reads:\n{body}{more}"


def _own_endings(raw: str, text: str, updated: str, exact: tuple[str, str] | None) -> str:
    """``updated`` with the line endings of ``raw``; ``text`` is ``raw`` with LF only.
    ``exact``: what was replaced by what, wherever it stood; None: one place, found by
    comparing the texts."""
    ends = re.findall(r"\r?\n", raw)
    if exact is None:
        head, _, _, tail = _apart(text, updated)
        gone, put = text[len(head) : len(text) - len(tail)], updated[len(head) :]
        pieces, put = [head, tail], put[: len(put) - len(tail)]
    else:
        gone, put = exact
        pieces = text.split(gone)
    # Lines quoted in both old_string and new_string are lines outside the edit too.
    before, old, new, after = _apart(gone, put)
    out: list[str] = []
    at = 0

    def keep(part: str) -> None:
        nonlocal at
        for line in part.split("\n")[:-1]:
            out.append(line + ends[at])
            at += 1
        out.append(part[part.rfind("\n") + 1 :])

    for n, piece in enumerate(pieces):
        if n:
            keep(before)
            out.append(new.replace("\n", ends[min(at, len(ends) - 1)]))
            at += old.count("\n")
            keep(after)
        keep(piece)
    return "".join(out)


def _apart(a: str, b: str) -> tuple[str, str, str, str]:
    """What ``a`` and ``b`` begin with, the rest of each, and what they end with."""
    n = _same(a, b)
    head, a, b = a[:n], a[n:], b[n:]
    n = _same(a[::-1], b[::-1])
    return head, a[: len(a) - n], b[: len(b) - n], a[len(a) - n :]


def _same(a: str, b: str) -> int:
    """How many characters both begin with."""
    pairs = enumerate(zip(a, b, strict=False))
    return next((i for i, (x, y) in pairs if x != y), min(len(a), len(b)))
