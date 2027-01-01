"""File tools: read, write, edit.

Contracts follow DSH's fs tools (MIT, see THIRD_PARTY_NOTICES.md): line-numbered
reads with offset/limit, read-before-change, literal edits that must match once.
When an exact edit match fails, a short cascade of conservative fallbacks (line-number
prefixes pasted from read output, trailing whitespace, indentation, Unicode
punctuation) is tried; a fallback is used only when it matches exactly one place.
"""

from __future__ import annotations

import asyncio
import stat
from pathlib import Path
from typing import Any

from karox6.core.messages import IMAGE_MAX_BYTES, IMAGE_TYPES
from karox6.tools.atomic import write_atomic
from karox6.tools.base import ToolContext, ToolResult
from karox6.tools.globs import list_files
from karox6.tools.text_files import (
    READ_MAX_FILE_BYTES,
    code_page,
    decode,
    is_binary,
    too_large,
    utf16,
)

READ_LIMIT = 2000
READ_MAX_LINE = 2000
READ_MAX_BYTES = 50 * 1024
STUB_BYTES = 1_000  # an unread file this small is replaced, and then shown
HELD_BYTES = 8_000  # one this small comes with the refusal to replace it


def display(path: Path, ctx: ToolContext) -> str:
    try:
        return path.relative_to(ctx.workspace).as_posix()
    except ValueError:
        return str(path)


class ReadTool:
    name = "read"
    description = (
        "Read a UTF-8 text file and return line-numbered content (`N: text`). Reads up to "
        f"{READ_LIMIT} lines from `offset` (1-based); use offset and limit to continue in large "
        "files. A directory path lists its entries. `file_paths` reads several whole files in "
        f"one call (together at most {READ_MAX_BYTES // 1024} KB). Use this tool, not shell "
        "commands like cat, to inspect files."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "Path to the file."},
            "offset": {"type": "integer", "description": "First line to read (1-based)."},
            "limit": {"type": "integer", "description": f"Lines to read (default {READ_LIMIT})."},
            "file_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Several files to read from the start, instead of file_path.",
            },
        },
    }
    read_only = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        many = args.get("file_paths")
        if isinstance(many, list) and many and not args.get("file_path"):
            if args.get("offset") or args.get("limit"):
                return ToolResult(
                    "Error: invalid arguments: offset and limit apply to file_path only; "
                    "file_paths reads whole files.",
                    is_error=True,
                )
            return _read_many([str(p) for p in many], ctx)
        raw = str(args.get("file_path") or args.get("path") or "")
        if not raw:
            return ToolResult(
                "Error: invalid arguments: give file_path (or file_paths).", is_error=True
            )
        span = int(args.get("offset") or 1), int(args.get("limit") or READ_LIMIT)
        result, _ = _read_file(raw, ctx, *span)
        if result.is_error and not ctx.resolve(raw).exists():
            named = await asyncio.to_thread(_of_that_name, ctx.resolve(raw).name, ctx)
            if len(named) == 1 and named[0].stat().st_size <= HELD_BYTES:
                found, _ = _read_file(str(named[0]), ctx, *span)
                found.content = f"{result.content[7:]} The only file of that name:\n{found.content}"
                return found
            if named:
                there = ", ".join(display(p, ctx) for p in named)
                result.content += f" Of that name there is: {there}"
        return result


def _of_that_name(name: str, ctx: ToolContext) -> list[Path]:
    """Where a mistyped path may have meant to go; nothing when that could be anywhere."""
    listed = sorted(p for p in list_files(ctx.workspace) if p.rpartition("/")[2] == name)
    root = ctx.workspace.resolve()  # a link must not lead out of the project unasked
    there = (ctx.workspace / p for p in listed[:6])
    found = [p for p in there if p.is_file() and p.resolve().is_relative_to(root)]
    return found if len(listed) <= 5 else []


READ_MAX_FILES = 20


def _read_many(paths: list[str], ctx: ToolContext) -> ToolResult:
    parts: list[str] = []
    images: list[Path] = []
    errors = 0
    budget = most = min(READ_MAX_BYTES, ctx.result_chars)
    skipped: list[str] = []
    for raw in paths[:READ_MAX_FILES]:
        if budget <= 0:
            skipped.append(raw[:200])
            continue
        result, used = _read_file(raw, ctx, 1, READ_LIMIT, budget)
        budget -= used if not result.is_error else len(result.content)
        errors += result.is_error
        parts.append(result.content)
        images.extend(result.images)
    skipped.extend(p[:200] for p in paths[READ_MAX_FILES:])
    if skipped:
        names = ", ".join(skipped[:20]) + (
            f" (+{len(skipped) - 20} more)" if len(skipped) > 20 else ""
        )
        parts.append(
            f"(Not read - this call reads at most {READ_MAX_FILES} files and "
            f"{most // 1024} KB: {names}. Read them in another call.)"
        )
    failed = errors == len(parts) and not skipped
    return ToolResult("\n\n".join(parts), is_error=failed, images=images)


def _read_file(
    raw: str, ctx: ToolContext, offset: int, limit: int, max_bytes: int | None = None
) -> tuple[ToolResult, int]:
    """One file's read result and the bytes of content it used."""
    path = ctx.resolve(raw)
    shown = display(path, ctx)
    if not path.exists():
        return ToolResult(f"Error: {shown} does not exist.", is_error=True), 0
    if path.is_dir():
        listing = _list_dir(path, shown)
        return ToolResult(listing), len(listing)
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            # A FIFO without a writer or a device would block the whole session.
            return ToolResult(f"Error: {shown} is not a regular file.", is_error=True), 0
        if info.st_size > READ_MAX_FILE_BYTES:
            return too_large(shown, info.st_size), 0
        data = path.read_bytes()
    except OSError as exc:
        return ToolResult(f"Error: cannot read {shown}: {exc}", is_error=True), 0
    codec = utf16(data)
    if codec is None and is_binary(data):
        return _binary_result(path, shown, data), 0
    lines, page = _text_lines(data, codec)
    total = len(lines)
    offset = max(offset, 1)
    limit = max(limit, 1)
    if total and offset > total:
        return (
            ToolResult(
                f"Error: offset {offset} is past the end of {shown} ({total} lines).", is_error=True
            ),
            0,
        )
    ctx.files.observe(path, info)  # from here on the model sees the file as it is
    ctx.files.record_read(path)
    if max_bytes is None:
        max_bytes = min(READ_MAX_BYTES, ctx.result_chars)
    return _numbered_lines(shown, lines, page, offset, limit, max_bytes=max_bytes)


def _binary_result(path: Path, shown: str, data: bytes) -> ToolResult:
    kind = IMAGE_TYPES.get(path.suffix.lower())
    if kind is not None and len(data) <= IMAGE_MAX_BYTES:
        # A picture: shown to a model that takes pictures, right after this result.
        note = f"{shown} is a picture ({kind}, {len(data)} bytes); it follows this result."
        return ToolResult(note, images=[path])
    return ToolResult(f"Error: {shown} is a binary file ({len(data)} bytes).", is_error=True)


def _text_lines(data: bytes, codec: str | None) -> tuple[list[str], str | None]:
    page = None if codec else code_page(data)
    content = data[2:].decode(codec) if codec else data.decode(page) if page else decode(data)
    lines = content.replace("\r\n", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines, page


def _numbered_lines(
    shown: str, lines: list[str], page: str | None, offset: int, limit: int, *, max_bytes: int
) -> tuple[ToolResult, int]:
    total = len(lines)
    out: list[str] = []
    size = 0
    last = offset - 1
    for number in range(offset, min(offset + limit, total + 1)):
        line = lines[number - 1]
        if len(line) > READ_MAX_LINE:
            line = line[:READ_MAX_LINE] + f"... (line truncated to {READ_MAX_LINE} chars)"
        entry = f"{number}: {line}"
        size += len(entry.encode("utf-8")) + 1
        if out and size > max_bytes:
            break
        out.append(entry)
        last = number
    if total == 0:
        footer = "(Empty file.)"
    elif last >= total:
        footer = f"(End of file - {total} lines.)"
    else:
        footer = f"(Showing lines {offset}-{last} of {total}. Use offset={last + 1} to continue.)"
    if page:
        footer += f" (The file is in {page}, not UTF-8; edit keeps that.)"
    body = "\n".join(out)
    used = sum(len(e.encode("utf-8")) + 1 for e in out)
    return (
        ToolResult(
            f"<path>{shown}</path>\n<type>file</type>\n<content>\n{body}\n\n{footer}\n</content>",
            meta={"lines": [offset, last], "total_lines": total},
        ),
        used,
    )


def _list_dir(path: Path, shown: str) -> str:
    try:
        entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as exc:
        return f"Error: cannot list {shown}: {exc}"
    names = [e.name + ("/" if e.is_dir() else "") for e in entries[:500]]
    more = f"\n({len(entries) - 500} more entries)" if len(entries) > 500 else ""
    return f"<path>{shown}</path>\n<type>directory</type>\n<entries>\n" + (
        "\n".join(names) + more + "\n</entries>"
    )


class WriteTool:
    name = "write"
    description = (
        "Create or fully replace a UTF-8 text file (parent directories are created). Read an "
        "existing file before overwriting it, and prefer edit for targeted changes."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "description": "Path to the file."},
            "content": {"type": "string", "description": "The complete new file content."},
        },
        "required": ["file_path", "content"],
    }
    read_only = False

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        path = ctx.resolve(str(args.get("file_path") or args.get("path") or ""))
        shown = display(path, ctx)
        content = str(args["content"])
        if path.is_dir():
            return ToolResult(f"Error: {shown} is a directory.", is_error=True)
        existed = path.exists()
        if existed and not path.is_file():  # reading a FIFO would wait for ever
            return ToolResult(f"Error: {shown} is not a regular file.", is_error=True)
        old, note = b"", ""
        if existed:
            stale = ctx.files.check_fresh(path)
            if stale:
                if not ctx.files.seen(path):
                    stale, note = await asyncio.to_thread(_unread, path, ctx, stale)
                stale = stale or ctx.files.check_fresh(path)
            if stale:
                return ToolResult(f"Error: {stale}", is_error=True)
            try:
                old = path.read_bytes()
            except OSError as exc:
                return ToolResult(f"Error: cannot read {shown}: {exc}", is_error=True)
        try:
            write_atomic(path, _as_before(content, old))
        except OSError as exc:
            return ToolResult(f"Error: cannot write {shown}: {exc}", is_error=True)
        ctx.files.record_write(path)
        lines = content.count("\n") + (0 if content.endswith("\n") or not content else 1)
        verb = "Updated" if existed else "Created"
        return ToolResult(
            f"{verb} {shown} ({lines} lines).{outside_note(ctx, path)}{note}",
            meta={"path": str(path)},
        )


def _unread(path: Path, ctx: ToolContext, stale: str) -> tuple[str, str]:
    """Why a file the model has not read is not replaced, or what to say after it was. A refusal
    costs a small model two or three steps, most often for an empty stub: one that git has as
    it is now is replaced at once, and a longer one comes with the refusal."""
    st = path.stat()
    data = path.read_bytes() if st.st_size <= HELD_BYTES else b"\0"
    if is_binary(data) or not ctx.files.in_git(path):
        return stale, ""
    lines = _text_lines(data, utf16(data))[0]
    if len(lines) > READ_LIMIT or any(len(line) > READ_MAX_LINE for line in lines):
        return stale, ""  # it would not see all of it
    if len(data) > STUB_BYTES:
        result, _used = _read_file(str(path), ctx, 1, READ_LIMIT)
        why = stale.rsplit(". ", 1)[0]
        return f"{why}. Retry if nothing here gets lost:\n{result.content}", ""
    # As a removal: shown like a file, a small model took it for what is there now.
    ctx.files.observe(path, st)  # a change from now on is noticed
    if not lines:
        return "", ""
    note = f" Your text replaced these {len(lines)} lines, which you had not read:\n"
    return "", note + "\n".join(f"- {line}" for line in lines)


def _as_before(content: str, old: bytes) -> bytes:
    """``content`` with the line endings and the byte order mark of the file it replaces:
    without its mark Windows PowerShell reads a script as being in the system's code page."""
    codec = utf16(old)
    was = old[2:].decode(codec) if codec else old.decode("latin-1")  # to count line endings
    crlfs, lfs = was.count("\r\n"), was.count("\n")
    if crlfs * 2 > lfs and "\r\n" not in content:
        content = content.replace("\n", "\r\n")
    if (codec or old.startswith(b"\xef\xbb\xbf")) and not content.startswith("\ufeff"):
        content = "\ufeff" + content
    return content.encode(codec or "utf-8", "replace")


def outside_note(ctx: ToolContext, path: Path) -> str:
    """A file outside the workspace: said once per result, so work on a scratch copy is
    not mistaken for a change to the project."""
    try:
        path.relative_to(ctx.workspace)
    except ValueError:
        return " (outside the workspace)"
    return ""
