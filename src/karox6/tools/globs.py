"""Files by name: glob patterns, what git ignores, the ``glob`` tool."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import stat
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from karox6.context.spill import write_spill
from karox6.tools.base import ToolContext, ToolResult
from karox6.tools.files import heavy_folders, leaving_out, repo_root

WALK_TIMEOUT_S = 15
SKIP_DIRS = {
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
GLOB_MAX = 100


def plain_glob(pattern: str, root: Path) -> str:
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


def list_files(root: Path) -> list[str]:
    """Paths relative to ``root`` (forward slashes), without what git ignores."""
    listed = _git_ls_files(root)
    return _walk(root) if listed is None else listed


def _walk(root: Path) -> list[str]:
    """Every file below ``root``, ignored ones too."""
    out: list[str] = []
    top = len(str(root)) + (not str(root).endswith(os.sep))
    until = time.monotonic() + WALK_TIMEOUT_S
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        folder = dirpath[top:].replace(os.sep, "/")
        out += [f"{folder}/{name}" for name in filenames] if folder else filenames
        if time.monotonic() > until:  # a disk of data below: what was found has to do
            break
    return out


def heavy_below(root: Path) -> list[str]:
    """The repository's huge untracked folders below ``root``, relative to it."""
    repo = repo_root(root)
    below = [repo / f for f in heavy_folders(repo) if (repo / f).is_relative_to(root)]
    return [folder.relative_to(root).as_posix() for folder in below if folder != root]


def _git_ls_files(root: Path) -> list[str] | None:
    listing = ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    try:
        proc = subprocess.run(
            [*listing, *leaving_out(heavy_below(root))],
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


def resolve_root(args: dict[str, Any], ctx: ToolContext) -> Path:
    raw = args.get("path")
    return ctx.resolve(str(raw)) if raw else ctx.workspace


def shown_path(path: Path, ctx: ToolContext) -> str:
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
        root = resolve_root(args, ctx)
        if not root.is_dir():
            return ToolResult(f"Error: {shown_path(root, ctx)} is not a directory.", is_error=True)
        pattern = str(args["pattern"])
        matches = await asyncio.to_thread(_glob, root, pattern)
        if not matches:
            return ToolResult("No files found.")
        prefix = rel_prefix(root, ctx)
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
    pattern = plain_glob(pattern, root)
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


def rel_prefix(base: Path, ctx: ToolContext) -> str:
    shown = shown_path(base, ctx)
    return "" if shown == "." else shown.rstrip("/") + "/"
