"""Search tools: glob (find files by path pattern) and grep (search contents).

ripgrep is used when it is on PATH. Without it (common in task containers) files are
listed with ``git ls-files`` inside a repository (so .gitignore is respected) or a
directory walk that skips VCS, virtualenv, cache and node_modules folders, and
contents are searched with Python's ``re``. Result shapes follow DSH (MIT).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import stat
import subprocess
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from functools import lru_cache
from pathlib import Path
from typing import Any

from karox6.context.spill import write_spill
from karox6.lifetime import bind_to_karox, join_karox_job
from karox6.tools.base import ToolContext, ToolResult
from karox6.tools.files import heavy_folders, leaving_out, repo_root

GLOB_MAX = 100
GREP_TIMEOUT_S = 60
WALK_TIMEOUT_S = 15
GREP_OUTPUT_BYTES = 8_000_000  # a word in every line of a large log: stop there
GREP_MAX = 250
GREP_LINE_MAX = 500
GREP_CONTEXT_MAX = 10
_SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".jj",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".idea",
}
Hit = tuple[str, int, str]  # file, line number, line (cut to GREP_LINE_MAX)
_RG_LINES = ["--no-heading", "--line-number", "--column", "--max-columns-preview"]
_RG_LINES.append(f"--max-columns={4 * GREP_LINE_MAX}")  # in bytes, so never a shorter line
_RG_FLAGS = {"content": _RG_LINES, "files": ["--files-with-matches"], "count": ["--count"]}
_MAX_FILE_BYTES = 4 * 1024 * 1024  # Python fallback: a larger file is read line by line
_MAX_PY_HITS = 50_000  # and no more matches than this are kept
_MATCH_LINE_CHARS = 5000  # Python fallback: longer lines are matched on this prefix


@lru_cache(maxsize=1)
def ripgrep() -> str | None:
    if os.environ.get("KAROX_NO_RG"):
        return None
    return shutil.which("rg")


# --- glob pattern matching (gitignore-like: no slash = match the basename anywhere) -------


def _plain_glob(pattern: str, root: Path) -> str:
    """The pattern relative to ``root``: ``./src/*.py`` and ``C:\\repo\\src\\*.py`` mean
    ``src/*.py``. A backslash stays before a bracket or brace (it takes it literally)."""
    pat = re.sub(r"\\(?![\[\]{}])", "/", pattern.strip())
    base = root.as_posix().rstrip("/") + "/"
    if os.path.normcase(pat).startswith(os.path.normcase(base)):
        pat = "/" + pat[len(base) :]
    return "/" + pat[2:] if pat.startswith("./") else pat


@lru_cache(maxsize=256)
def glob_regex(pattern: str) -> re.Pattern[str]:
    pat = re.sub(r"\\(?![\[\]{}])", "/", pattern.strip())
    anchored = "/" in pat.rstrip("/")
    body = _glob_body(pat.removeprefix("./").removeprefix("/"))
    prefix = "" if anchored else "(?:.*/)?"
    return re.compile(f"^{prefix}{body}$", re.IGNORECASE if os.name == "nt" else 0)


def _glob_body(pat: str) -> str:
    out = []
    i = 0
    while i < len(pat):
        ch = pat[i]
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pat.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if ch == "\\" and i + 1 < len(pat):
            out.append(re.escape(pat[i + 1]))
            i += 2
            continue
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch == "{":
            end, alts = _alternatives(pat, i)
            if end > i:
                out.append("(?:" + "|".join(map(_glob_body, alts)) + ")")
                i = end + 1
                continue
            out.append(re.escape(ch))
        elif ch == "[":
            end = pat.find("]", i + 1)
            if end > i:
                body = pat[i + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body + "]")
                i = end + 1
                continue
            out.append(re.escape(ch))
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out)


def _alternatives(pat: str, start: int) -> tuple[int, list[str]]:
    """Where the brace group at ``start`` ends (-1: never) and what stands between its commas."""
    depth, begin, alts = 0, start + 1, []
    for i in range(start, len(pat)):
        if pat[i] == "{":
            depth += 1
        elif pat[i] in ",}" and depth == 1:
            alts.append(pat[begin:i])
            begin = i + 1
        if pat[i] == "}":
            depth -= 1
            if not depth:
                return i, alts
    return -1, []


def _list_files(root: Path) -> list[str]:
    """Paths relative to ``root`` (forward slashes), without what git ignores."""
    listed = _git_ls_files(root)
    return _walk(root) if listed is None else listed


def _walk(root: Path) -> list[str]:
    """Every file below ``root``, ignored ones too."""
    out: list[str] = []
    top = len(str(root)) + (not str(root).endswith(os.sep))
    until = time.monotonic() + WALK_TIMEOUT_S
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        folder = dirpath[top:].replace(os.sep, "/")
        out += [f"{folder}/{name}" for name in filenames] if folder else filenames
        if time.monotonic() > until:  # a disk of data below: what was found has to do
            break
    return out


def _skipped(root: Path) -> list[str]:
    """The repository's huge untracked folders below ``root``, relative to it."""
    repo = repo_root(root)
    below = [repo / f for f in heavy_folders(repo) if (repo / f).is_relative_to(root)]
    return [folder.relative_to(root).as_posix() for folder in below if folder != root]


def _git_ls_files(root: Path) -> list[str] | None:
    listing = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    try:
        proc = subprocess.run(
            [*listing, *leaving_out(_skipped(root))],
            cwd=root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return [p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p]


def _resolve_root(args: dict[str, Any], ctx: ToolContext) -> Path:
    raw = args.get("path")
    return ctx.resolve(str(raw)) if raw else ctx.workspace


def _shown(path: Path, ctx: ToolContext) -> str:
    try:
        rel = path.relative_to(ctx.workspace).as_posix()
        return rel or "."
    except ValueError:
        return path.as_posix()


class GlobTool:
    name = "glob"
    description = (
        "Find files whose paths match a glob pattern (`**/*.py`, `src/**/test_*.py`, "
        "`*.{js,ts}`; a pattern without `/` matches file names at any depth). Returns up to "
        f"{GLOB_MAX} paths, newest first; .gitignore'd files are skipped unless nothing else "
        "matches. Use this tool, not shell find, to discover files."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Glob pattern."},
            "path": {"type": "string", "description": "Directory to search (default: workspace)."},
        },
        "required": ["pattern"],
    }
    read_only = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        root = _resolve_root(args, ctx)
        if not root.is_dir():
            return ToolResult(f"Error: {_shown(root, ctx)} is not a directory.", is_error=True)
        pattern = str(args["pattern"])
        matches = await asyncio.to_thread(_glob, root, pattern)
        if not matches:
            return ToolResult("No files found.")
        prefix = _prefix(root, ctx)
        paths = [prefix + m for m in matches]
        if len(paths) <= GLOB_MAX:
            return ToolResult("\n".join(paths))
        spill = write_spill(ctx.spill_dir, "glob", "\n".join(paths))
        return ToolResult(
            "\n".join(paths[:GLOB_MAX])
            + f"\n\n({len(paths)} files matched; showing the {GLOB_MAX} newest. Full list: "
            f"{spill}. Narrow the pattern or path.)"
        )


def _glob(root: Path, pattern: str) -> list[str]:
    pattern = _plain_glob(pattern, root)
    regex = glob_regex(pattern)
    stamped = _stamped(root, regex, _git_ls_files(root) or [])
    if not stamped:  # among the ignored files, or no repository
        stamped = _stamped(root, regex, _walk(root))
    if not stamped and re.search(r"(?<!\\)\[", pattern):  # a folder of Next.js: app/[id]/page.tsx
        return _glob(root, re.sub(r"(?<!\\)([\[\]])", r"\\\1", pattern))
    stamped.sort(key=lambda item: (-item[0], item[1]))
    return [rel for _, rel in stamped]


def _stamped(root: Path, regex: re.Pattern[str], files: list[str]) -> list[tuple[float, str]]:
    out: list[tuple[float, str]] = []
    for rel in files:
        if regex.match(rel):
            with contextlib.suppress(OSError):  # listed by git, deleted on disk
                st = (root / rel).stat()
                if stat.S_ISREG(st.st_mode):  # not a submodule
                    out.append((st.st_mtime, rel))
    return out


class GrepTool:
    name = "grep"
    description = (
        "Search file contents with a regular expression (ripgrep/Python syntax). Returns "
        f"matching lines with line numbers, grouped by file, up to {GREP_MAX} matches; "
        "`include` limits the search to files matching one glob (e.g. `*.py`), `context` adds "
        "that many lines around each match, `literal` searches for the exact text, "
        "`ignore_case` ignores case, and `output` = `files` or `count` lists only the "
        "matching files or match counts per file. Skips .gitignore'd and binary files. Use "
        "this tool, not shell grep or rg."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Regular expression (text if literal)."},
            "path": {
                "type": "string",
                "description": "File or directory to search (default: workspace).",
            },
            "include": {"type": "string", "description": "Glob for file names, e.g. `*.py`."},
            "context": {
                "type": "integer",
                "description": f"Lines before and after each match (0-{GREP_CONTEXT_MAX}).",
            },
            "literal": {"type": "boolean", "description": "Treat pattern as plain text."},
            "ignore_case": {"type": "boolean", "description": "Case-insensitive search."},
            "output": {
                "type": "string",
                "enum": ["content", "files", "count"],
                "description": "content (default): matching lines; files: file paths only; "
                "count: matches per file.",
            },
        },
        "required": ["pattern"],
    }
    read_only = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        root = _resolve_root(args, ctx)
        if not root.exists():
            return ToolResult(f"Error: {_shown(root, ctx)} does not exist.", is_error=True)
        pattern = str(args["pattern"])
        literal, ignore_case = bool(args.get("literal")), bool(args.get("ignore_case"))
        include = str(args.get("include") or "") or None
        mode = str(args.get("output") or "content")
        if mode not in ("content", "files", "count"):
            return ToolResult("Error: output must be content, files or count.", is_error=True)
        try:
            context = max(0, min(int(args.get("context") or 0), GREP_CONTEXT_MAX))
        except (TypeError, ValueError):
            return ToolResult("Error: context must be an integer.", is_error=True)
        base = root if root.is_dir() else root.parent
        include = include and _plain_glob(include, base)
        hits: list[Hit] | None = None
        counts: dict[str, int] | None = None
        complete = True
        unread: list[str] = []
        rg = ripgrep()
        if rg:
            flags = ["--fixed-strings"] * literal + ["--ignore-case"] * ignore_case
            found = await _run_rg(rg, root, pattern, include, *flags, *_RG_FLAGS[mode])
            if isinstance(found, ToolResult):
                return found
            if found is not None:
                output, complete = found
                if mode == "count":
                    counts = _parse_counts(output, root)
                elif mode == "files":
                    hits = [(_rel(path, root), 1, "") for path in output.split("\0")[:-1]]
                else:
                    hits = await asyncio.to_thread(_parse_rg, output, root)
        if hits is None and counts is None:
            try:
                regex = re.compile(
                    re.escape(pattern) if literal else pattern, re.IGNORECASE if ignore_case else 0
                )
            except re.error as exc:
                return ToolResult(f"Error: invalid regular expression: {exc}", is_error=True)
            hits, complete, unread = await asyncio.to_thread(_grep_py, root, regex, include, mode)
        if counts is None and mode == "count":
            counts = Counter(rel for rel, _, _ in hits or [])
        if counts is not None:
            result = _format_counts(counts, base, ctx)
        elif mode == "files":
            result = _format_files(hits or [], base, ctx)
        else:
            if context:
                hits = await asyncio.to_thread(_with_context, hits or [], base, context)
            result = _format_hits(hits or [], base, ctx)
        if not complete:
            result.content += (
                "\n\n(Too many matches: the search stopped early, so files and matches are "
                "missing here. `output: count` counts them all.)"
            )
        if unread:
            names = ", ".join(_prefix(base, ctx) + rel for rel in unread[:5])
            result.content += (
                f"\n\n(Not searched to the end, {GREP_TIMEOUT_S} s were over: {names}"
                + (f" and {len(unread) - 5} more files" if len(unread) > 5 else "")
                + ". Narrow the search with `path` or `include`.)"
            )
        if skipped := [f"{_prefix(root, ctx)}{folder}/" for folder in _skipped(root)]:
            shown = ", ".join(skipped[:5]) + (", ..." if len(skipped) > 5 else "")
            result.content += (
                f"\n\n(Not searched: untracked folders with very many files: {shown}. To "
                "search one, give it as `path`.)"
            )
        return result


async def _run_rg(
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
    for folder in sorted(f for f in _SKIP_DIRS if f.startswith(".")):
        argv += ["--glob", "!" + folder]
    for folder in _skipped(root):  # after the include: the last glob that matches wins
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


def _parse_rg(output: str, root: Path) -> list[Hit]:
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
        line = _cut_line(text.rstrip("\r"), int(column))
        hits.append((_rel(path, root), int(number), line))
    return hits


def _parse_counts(output: str, root: Path) -> dict[str, int]:
    rows = (row.partition("\0") for row in output.split("\n"))
    return {_rel(path, root): int(count) for path, found, count in rows if found}


def _rel(path: str, root: Path) -> str:
    return path.replace("\\", "/").removeprefix("./") if root.is_dir() else root.name


def _cut_line(line: str, column: int = 1) -> str:
    if len(line) <= GREP_LINE_MAX:
        return line
    where = f"; the match is at column {column}" if column > GREP_LINE_MAX else ""
    return f"{line[:GREP_LINE_MAX]} (truncated{where})"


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


def _lines_at(path: Path, wanted: set[int]) -> dict[int, str]:
    """The lines with these numbers; a log of gigabytes is read past, not kept."""
    found: dict[int, str] = {}
    number, last, fresh = 0, max(wanted), True
    with path.open("rb") as file:
        while piece := file.readline(4 * _MATCH_LINE_CHARS):
            if fresh:
                number += 1
                if number > last:
                    break
                if number in wanted:
                    found[number] = piece.decode("utf-8", "replace").removesuffix("\n")
                    found[number] = found[number].removesuffix("\r")
            fresh = piece.endswith(b"\n")
    return found


def _with_context(hits: list[Hit], base: Path, context: int) -> list[Hit]:
    """Matches plus ``context`` surrounding lines. Context lines carry a negative line
    number; a gap between windows is a ``(rel, 0, "")`` separator."""
    by_file: dict[str, dict[int, str]] = {}
    for rel, number, line in hits:
        by_file.setdefault(rel, {})[number] = line
    out: list[Hit] = []
    for rel, numbers in by_file.items():
        wanted: set[int] = set()
        for n in numbers:
            wanted.update(range(max(n - context, 1), n + context + 1))
        try:
            lines = _lines_at(base / rel, wanted)
        except OSError:
            out.extend(h for h in hits if h[0] == rel)
            continue
        previous = None
        for n in sorted(lines.keys() | numbers.keys()):
            if previous is not None and n != previous + 1:
                out.append((rel, 0, ""))
            found = numbers.get(n)
            out.append((rel, -n, _cut_line(lines[n])) if found is None else (rel, n, found))
            previous = n
    return out


def _prefix(base: Path, ctx: ToolContext) -> str:
    shown = _shown(base, ctx)
    return "" if shown == "." else shown.rstrip("/") + "/"


def _format_files(hits: list[Hit], base: Path, ctx: ToolContext) -> ToolResult:
    if not hits:
        return ToolResult("No matches found.")
    prefix = _prefix(base, ctx)
    files = [prefix + rel for rel in dict.fromkeys(rel for rel, _, _ in hits)]
    if len(files) <= GLOB_MAX:
        return ToolResult("\n".join(files))
    spill = write_spill(ctx.spill_dir, "grep", "\n".join(files))
    return ToolResult(
        "\n".join(files[:GLOB_MAX])
        + f"\n\n({len(files)} files match; showing {GLOB_MAX}. Full list: {spill}.)"
    )


def _format_counts(counts: dict[str, int], base: Path, ctx: ToolContext) -> ToolResult:
    if not counts:
        return ToolResult("No matches found.")
    prefix = _prefix(base, ctx)
    rows = [f"{prefix}{rel}: {n}" for rel, n in counts.items()]
    return ToolResult(
        "\n".join(rows) + f"\n\n{sum(counts.values())} matches in {len(counts)} files."
    )


def _format_hits(hits: list[Hit], base: Path, ctx: ToolContext) -> ToolResult:
    if not hits:
        return ToolResult("No matches found.")
    prefix = _prefix(base, ctx)
    matches = sum(1 for _, n, _ in hits if n > 0)

    def render(items: list[Hit]) -> str:
        blocks: list[str] = []
        current = None
        for rel, number, line in items:
            if rel != current:
                if current is not None:
                    blocks.append("")
                blocks.append(prefix + rel)
                current = rel
            if number == 0:
                blocks.append("--")
                continue
            mark = ":" if number > 0 else "-"
            blocks.append(f"Line {abs(number)}{mark} {line}")
        return "\n".join(blocks)

    if matches <= GREP_MAX:
        return ToolResult(render(hits))
    seen, cut = 0, len(hits)
    for i, (_, n, _) in enumerate(hits):
        seen += n > 0
        if seen > GREP_MAX:
            cut = i
            break
    spill = write_spill(ctx.spill_dir, "grep", render(hits))
    return ToolResult(
        render(hits[:cut])
        + f"\n\n({matches} matches; showing the first {GREP_MAX}. Full list: {spill}. "
        "Narrow the pattern, path or include.)"
    )
