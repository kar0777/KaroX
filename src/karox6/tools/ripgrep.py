"""Search with ripgrep, when it is installed."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
from functools import lru_cache
from pathlib import Path

from karox6.lifetime import bind_to_karox, join_karox_job
from karox6.tools.base import ToolResult
from karox6.tools.globs import SKIP_DIRS, heavy_below

GREP_TIMEOUT_S = 60

GREP_OUTPUT_BYTES = 8_000_000  # a word in every line of a large log: stop there
GREP_LINE_MAX = 500
Hit = tuple[str, int, str]  # file, line number, line (cut to GREP_LINE_MAX)
RG_LINES = [
    "--no-heading",
    "--line-number",
    "--column",
    "--max-columns-preview",
    f"--max-columns={4 * GREP_LINE_MAX}",  # in bytes, so never a shorter line
]
RG_FLAGS = {"content": RG_LINES, "files": ["--files-with-matches"], "count": ["--count"]}


@lru_cache(maxsize=1)
def ripgrep() -> str | None:
    if os.environ.get("KAROX_NO_RG"):
        return None
    return shutil.which("rg")


async def run_rg(
    rg: str, root: Path, pattern: str, include: str | None, *flags: str
) -> tuple[str, bool] | ToolResult | None:
    """ripgrep's output and whether it is complete; a ToolResult for an error the model
    can act on; None to fall back."""
    # --crlf: $ also matches before CRLF, so anchors work in Windows-style files.
    argv = [rg, "--no-config", "--crlf", "--color", "never", "--null", "--with-filename"]
    argv.append("--hidden")  # .github and .env.example belong to the project
    argv += [*flags, "--regexp", pattern]
    if include:
        argv += ["--glob", include]
    for folder in sorted(f for f in SKIP_DIRS if f.startswith(".")):
        argv += ["--glob", "!" + folder]
    for folder in heavy_below(root):  # after the include: the last glob that matches wins
        argv += ["--glob", "!/" + re.sub(r"([\\*?\[\]{}!])", r"\\\1", folder)]
    argv += ["--", "." if root.is_dir() else root.name]
    join_karox_job()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(root if root.is_dir() else root.parent),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    bind_to_karox(proc.pid)
    assert proc.stdout is not None
    assert proc.stderr is not None
    stdout, out = proc.stdout, bytearray()

    async def collect() -> None:
        while len(out) <= GREP_OUTPUT_BYTES and (chunk := await stdout.read(65536)):
            out.extend(chunk)

    errors = asyncio.create_task(proc.stderr.read())
    try:
        async with asyncio.timeout(GREP_TIMEOUT_S):
            await collect()
            complete = len(out) <= GREP_OUTPUT_BYTES
            if complete:
                await proc.wait()
                err = await errors
    except TimeoutError:  # the slower search in Python would take longer still
        return ToolResult(
            f"Error: the search took more than {GREP_TIMEOUT_S} s and was stopped. Narrow it "
            "with `path` or `include`.",
            is_error=True,
        )
    finally:
        errors.cancel()
        if proc.returncode is None:  # stopped early: rg must not search on
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.communicate(), 5)
    if complete and proc.returncode not in (0, 1):
        message = err.decode("utf-8", "replace").strip()
        if "regex" in message.lower():
            return ToolResult(f"Error: invalid regular expression: {message}", is_error=True)
        # An unreadable file also ends in an error, after everything else was searched.
        if not message or not all("(os error " in line for line in message.splitlines()):
            return None
    if not complete:
        # Whole rows only; a list of files has no line breaks.
        del out[out.rfind(b"\n" if b"\n" in out else b"\0") + 1 :]
    return out.decode("utf-8", "replace"), complete


def parse_rg(output: str, root: Path) -> list[Hit]:
    """Matches from lines of "file NUL line:column:text"."""
    hits: list[Hit] = []
    # rg ends a line with "\n" only; splitlines() would also split on U+2028 and others.
    for row in output.split("\n"):
        path, found, rest = row.partition("\0")
        if not found:  # a note such as "binary file matches"
            continue
        number, _, rest = rest.partition(":")
        column, _, text = rest.partition(":")
        if not column.isdigit():  # rg names no column for an empty match before "\r\r\n"
            column, text = "1", rest
        line = cut_line(text.rstrip("\r"), int(column))
        hits.append((relative(path, root), int(number), line))
    return hits


def parse_counts(output: str, root: Path) -> dict[str, int]:
    rows = (row.partition("\0") for row in output.split("\n"))
    return {relative(path, root): int(count) for path, found, count in rows if found}


def relative(path: str, root: Path) -> str:
    return path.replace("\\", "/").removeprefix("./") if root.is_dir() else root.name


def cut_line(line: str, column: int = 1) -> str:
    if len(line) <= GREP_LINE_MAX:
        return line
    where = f"; the match is at column {column}" if column > GREP_LINE_MAX else ""
    return f"{line[:GREP_LINE_MAX]} (truncated{where})"
