"""Search tools: glob (find files by path pattern) and grep (search contents).

ripgrep is used when it is on PATH. Without it (common in task containers) files are
listed with ``git ls-files`` inside a repository (so .gitignore is respected) or a
directory walk that skips VCS, virtualenv, cache and node_modules folders, and
contents are searched with Python's ``re``. Result shapes follow DSH (MIT).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import time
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
_MAX_FILE_BYTES = 4 * 1024 * 1024
_MATCH_LINE_CHARS = 5000  # Python fallback: longer lines are matched on this prefix


@lru_cache(maxsize=1)
def ripgrep() -> str | None:
    if os.environ.get("KAROX_NO_RG"):
        return None
    return shutil.which("rg")


# --- glob pattern matching (gitignore-like: no slash = match the basename anywhere) -------


@lru_cache(maxsize=256)
def glob_regex(pattern: str) -> re.Pattern[str]:
    pat = pattern.replace("\\", "/").strip()
    if pat.startswith("./"):
        pat = pat[2:]
    anchored = "/" in pat.rstrip("/")
    if pat.startswith("/"):
        pat = pat[1:]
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
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch == "{":
            end = pat.find("}", i)
            if end > i:
                alts = pat[i + 1 : end].split(",")
                out.append("(?:" + "|".join(re.escape(a) for a in alts) + ")")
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
    body = "".join(out)
    prefix = "" if anchored else "(?:.*/)?"
    return re.compile(f"^{prefix}{body}$", re.IGNORECASE if os.name == "nt" else 0)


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
    regex = glob_regex(pattern)
    stamped = _stamped(root, regex, _git_ls_files(root) or [])
    if not stamped:  # among the ignored files, or no repository
        stamped = _stamped(root, regex, _walk(root))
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
        hits: list[tuple[str, int, str]] | None = None
        rg = ripgrep()
        if rg:
            flags = ["--fixed-strings"] * literal + ["--ignore-case"] * ignore_case
            found = await _grep_rg(rg, root, pattern, include, *flags)
            if isinstance(found, ToolResult):
                return found
            hits = found
        if hits is None:
            try:
                regex = re.compile(
                    re.escape(pattern) if literal else pattern, re.IGNORECASE if ignore_case else 0
                )
            except re.error as exc:
                return ToolResult(f"Error: invalid regular expression: {exc}", is_error=True)
            hits = await asyncio.to_thread(_grep_py, root, regex, include)
        if mode == "files":
            result = _format_files(hits, base, ctx)
        elif mode == "count":
            result = _format_counts(hits, base, ctx)
        else:
            if context:
                hits = await asyncio.to_thread(_with_context, hits, base, context)
            result = _format_hits(hits, base, ctx)
        if skipped := [f"{_prefix(root, ctx)}{folder}/" for folder in _skipped(root)]:
            shown = ", ".join(skipped[:5]) + (", ..." if len(skipped) > 5 else "")
            result.content += (
                f"\n\n(Not searched: untracked folders with very many files: {shown}. To "
                "search one, give it as `path`.)"
            )
        return result


async def _grep_rg(
    rg: str, root: Path, pattern: str, include: str | None, *flags: str
) -> list[tuple[str, int, str]] | ToolResult | None:
    """Matches from ripgrep; a ToolResult for an invalid pattern; None to fall back."""
    # --crlf: $ also matches before CRLF, so anchors work in Windows-style files.
    argv = [rg, "--no-config", "--json", "--crlf", *flags, "--regexp", pattern]
    if include:
        argv += ["--glob", include]
    for folder in _skipped(root):  # after the include: the last glob that matches wins
        argv += ["--glob", "!/" + re.sub(r"([\\*?\[\]{}!])", r"\\\1", folder)]
    argv.append(".")
    cwd = root if root.is_dir() else root.parent
    if not root.is_dir():
        argv[-1] = root.name
    join_karox_job()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return None
    bind_to_karox(proc.pid)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), GREP_TIMEOUT_S)
    except TimeoutError:  # the slower search in Python would take longer still
        return ToolResult(
            f"Error: the search took more than {GREP_TIMEOUT_S} s and was stopped. Narrow it "
            "with `path` or `include`.",
            is_error=True,
        )
    finally:
        if proc.returncode is None:  # timed out or cancelled: rg must not search on
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)
    if proc.returncode not in (0, 1):
        message = err.decode("utf-8", "replace").strip()
        if "regex" in message.lower():
            return ToolResult(f"Error: invalid regular expression: {message}", is_error=True)
        return None
    hits: list[tuple[str, int, str]] = []
    # One JSON event per "\n": rg leaves U+2028/U+0085 unescaped, and splitlines() cut
    # such a match in two and dropped it.
    for line in out.decode("utf-8", "replace").split("\n"):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "match":
            continue
        data = event["data"]
        path_text = data["path"].get("text")
        if path_text is None:
            continue
        rel = path_text.replace("\\", "/")
        rel = rel[2:] if rel.startswith("./") else rel
        if not root.is_dir():
            rel = root.name
        text = data["lines"].get("text") or "(line is not valid UTF-8)"
        hits.append((rel, int(data["line_number"]), text.rstrip("\r\n")))
    return hits


def _grep_py(root: Path, regex: re.Pattern[str], include: str | None) -> list[tuple[str, int, str]]:
    if root.is_file():
        files, base = [root.name], root.parent
    else:
        files, base = _list_files(root), root
    inc = glob_regex(include) if include else None
    # The whole-file prefilter must read ^ and $ per line, as the line search (and rg) do:
    # without MULTILINE, "^def x" matched only on a file's first line.
    whole = re.compile(regex.pattern, regex.flags | re.MULTILINE)
    hits: list[tuple[str, int, str]] = []
    for rel in files:
        if inc is not None and not inc.match(rel):
            continue
        path = base / rel
        try:
            if path.stat().st_size > _MAX_FILE_BYTES:
                continue
            data = path.read_bytes()
        except OSError:
            continue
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
            if regex.search(line):
                hits.append((rel, number, line))
    return hits


def _with_context(
    hits: list[tuple[str, int, str]], base: Path, context: int
) -> list[tuple[str, int, str]]:
    """Matches plus ``context`` surrounding lines. Context lines carry a negative line
    number; a gap between windows is a ``(rel, 0, "")`` separator."""
    by_file: dict[str, list[int]] = {}
    for rel, number, _ in hits:
        by_file.setdefault(rel, []).append(number)
    out: list[tuple[str, int, str]] = []
    for rel, numbers in by_file.items():
        try:
            raw = (base / rel).read_bytes().decode("utf-8", "replace")
            lines = raw.replace("\r\n", "\n").split("\n")
        except OSError:
            out.extend(h for h in hits if h[0] == rel)
            continue
        if lines and lines[-1] == "":
            lines.pop()  # the final newline does not start a line
        matched = set(numbers)
        wanted: set[int] = set()
        for n in numbers:
            wanted.update(range(max(n - context, 1), min(n + context, len(lines)) + 1))
        previous = None
        for n in sorted(wanted):
            if previous is not None and n != previous + 1:
                out.append((rel, 0, ""))
            out.append((rel, n if n in matched else -n, lines[n - 1]))
            previous = n
    return out


def _prefix(base: Path, ctx: ToolContext) -> str:
    shown = _shown(base, ctx)
    return "" if shown == "." else shown.rstrip("/") + "/"


def _format_files(hits: list[tuple[str, int, str]], base: Path, ctx: ToolContext) -> ToolResult:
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


def _format_counts(hits: list[tuple[str, int, str]], base: Path, ctx: ToolContext) -> ToolResult:
    if not hits:
        return ToolResult("No matches found.")
    prefix = _prefix(base, ctx)
    counts: dict[str, int] = {}
    for rel, _, _ in hits:
        counts[rel] = counts.get(rel, 0) + 1
    rows = [f"{prefix}{rel}: {n}" for rel, n in counts.items()]
    return ToolResult("\n".join(rows) + f"\n\n{len(hits)} matches in {len(counts)} files.")


def _format_hits(hits: list[tuple[str, int, str]], base: Path, ctx: ToolContext) -> ToolResult:
    if not hits:
        return ToolResult("No matches found.")
    prefix = _prefix(base, ctx)
    matches = sum(1 for _, n, _ in hits if n > 0)

    def render(items: list[tuple[str, int, str]]) -> str:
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
            shown = line if len(line) <= GREP_LINE_MAX else line[:GREP_LINE_MAX] + " (truncated)"
            mark = ":" if number > 0 else "-"
            blocks.append(f"Line {abs(number)}{mark} {shown}")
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
