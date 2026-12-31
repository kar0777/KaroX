"""Search tools: glob (find files by path pattern) and grep (search contents).

ripgrep is used when it is on PATH. Without it (common in task containers) files are
listed with ``git ls-files`` inside a repository (so .gitignore is respected) or a
directory walk that skips VCS, virtualenv, cache and node_modules folders, and
contents are searched with Python's ``re``. Result shapes follow DSH (MIT).
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from karox6.context.spill import write_spill
from karox6.tools.base import ToolContext, ToolResult
from karox6.tools.globs import (
    GLOB_MAX,
    heavy_below,
    plain_glob,
    rel_prefix,
    resolve_root,
    shown_path,
)
from karox6.tools.grep_python import MATCH_LINE_CHARS, grep_py
from karox6.tools.ripgrep import (
    GREP_LINE_MAX,
    GREP_TIMEOUT_S,
    RG_FLAGS,
    RG_LINES,
    Hit,
    cut_line,
    parse_counts,
    parse_rg,
    relative,
    ripgrep,
    run_rg,
)

GREP_MAX = 250
GREP_CONTEXT_MAX = 10
RG_LINES.append(f"--max-columns={4 * GREP_LINE_MAX}")  # in bytes, so never a shorter line


# --- glob pattern matching (gitignore-like: no slash = match the basename anywhere) -------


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
        root = resolve_root(args, ctx)
        if not root.exists():
            return ToolResult(f"Error: {shown_path(root, ctx)} does not exist.", is_error=True)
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
        include = include and plain_glob(include, base)
        matches = await _search(
            root, pattern, include, mode, literal=literal, ignore_case=ignore_case
        )
        if isinstance(matches, ToolResult):
            return matches
        result = await matches.format(mode, base, context, ctx)
        matches.note_limits(result, root, base, ctx)
        return result


@dataclass(slots=True)
class _Matches:
    hits: list[Hit] = field(default_factory=list)
    counts: dict[str, int] | None = None
    complete: bool = True
    unread: list[str] = field(default_factory=list)

    async def format(self, mode: str, base: Path, context: int, ctx: ToolContext) -> ToolResult:
        if mode == "count":
            counts = self.counts
            if counts is None:
                counts = Counter(rel for rel, _, _ in self.hits)
            return _format_counts(counts, base, ctx)
        if mode == "files":
            return _format_files(self.hits, base, ctx)
        hits = self.hits
        if context:
            hits = await asyncio.to_thread(_with_context, hits, base, context)
        return _format_hits(hits, base, ctx)

    def note_limits(self, result: ToolResult, root: Path, base: Path, ctx: ToolContext) -> None:
        if not self.complete:
            result.content += (
                "\n\n(Too many matches: the search stopped early, so files and matches are "
                "missing here. `output: count` counts them all.)"
            )
        if self.unread:
            names = ", ".join(rel_prefix(base, ctx) + rel for rel in self.unread[:5])
            result.content += (
                f"\n\n(Not searched to the end, {GREP_TIMEOUT_S} s were over: {names}"
                + (f" and {len(self.unread) - 5} more files" if len(self.unread) > 5 else "")
                + ". Narrow the search with `path` or `include`.)"
            )
        if skipped := [f"{rel_prefix(root, ctx)}{folder}/" for folder in heavy_below(root)]:
            shown = ", ".join(skipped[:5]) + (", ..." if len(skipped) > 5 else "")
            result.content += (
                f"\n\n(Not searched: untracked folders with very many files: {shown}. To "
                "search one, give it as `path`.)"
            )


async def _search(
    root: Path, pattern: str, include: str | None, mode: str, *, literal: bool, ignore_case: bool
) -> _Matches | ToolResult:
    rg = ripgrep()
    if rg:
        flags = ["--fixed-strings"] * literal + ["--ignore-case"] * ignore_case
        found = await run_rg(rg, root, pattern, include, *flags, *RG_FLAGS[mode])
        if isinstance(found, ToolResult):
            return found
        if found is not None:
            output, complete = found
            if mode == "count":
                return _Matches(counts=parse_counts(output, root), complete=complete)
            if mode == "files":
                hits = [(relative(path, root), 1, "") for path in output.split("\0")[:-1]]
            else:
                hits = await asyncio.to_thread(parse_rg, output, root)
            return _Matches(hits, complete=complete)
    try:
        regex = re.compile(
            re.escape(pattern) if literal else pattern, re.IGNORECASE if ignore_case else 0
        )
    except re.error as exc:
        return ToolResult(f"Error: invalid regular expression: {exc}", is_error=True)
    hits, complete, unread = await asyncio.to_thread(grep_py, root, regex, include, mode)
    return _Matches(hits, complete=complete, unread=unread)


def _lines_at(path: Path, wanted: set[int]) -> dict[int, str]:
    """The lines with these numbers; a log of gigabytes is read past, not kept."""
    found: dict[int, str] = {}
    number, last, fresh = 0, max(wanted), True
    with path.open("rb") as file:
        while piece := file.readline(4 * MATCH_LINE_CHARS):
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
            out.append((rel, -n, cut_line(lines[n])) if found is None else (rel, n, found))
            previous = n
    return out


def _format_files(hits: list[Hit], base: Path, ctx: ToolContext) -> ToolResult:
    if not hits:
        return ToolResult("No matches found.")
    prefix = rel_prefix(base, ctx)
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
    prefix = rel_prefix(base, ctx)
    rows = [f"{prefix}{rel}: {n}" for rel, n in counts.items()]
    return ToolResult(
        "\n".join(rows) + f"\n\n{sum(counts.values())} matches in {len(counts)} files."
    )


def _format_hits(hits: list[Hit], base: Path, ctx: ToolContext) -> ToolResult:
    if not hits:
        return ToolResult("No matches found.")
    prefix = rel_prefix(base, ctx)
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
