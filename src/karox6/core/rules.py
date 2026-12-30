"""The project's own instruction files (AGENTS.md, CLAUDE.md, KAROX.md).

Those from the git root down to the workspace, and the user's own from the KaroX home, are
part of the system prompt. One deeper in the tree is shown with the result of the first call
that touches its folder: a repository may have dozens, and each is about its own part.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md", "KAROX.md", "CLAUDE.local.md")
INSTRUCTIONS_MAX_CHARS = 32_000
STEP_MAX_CHARS = 16_000  # what one step's calls may add
IMPORT_DEPTH = 4

# Other people's code: its instructions are not this project's.
_FOREIGN = {".git", "node_modules", "vendor", "site-packages", ".venv", "venv"}
_FENCE = re.compile(r"^(```|~~~).*?^\1[^\n]*$|`[^`\n]*`", re.M | re.S)
_IMPORT = re.compile(r"(?:^|(?<=\s))@([^\s`@,;:]*[^\s`@,;:.)])")
_PATCHED = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$|^\*\*\* Move to: (.+)$", re.M)
_WORD = re.compile(r"[^\s'\"`;|&<>()=]+")
_CD = re.compile(r"^\s*cd\s+(\"[^\"]+\"|'[^']+'|[^\s;&|]+)\s*(?:&&|;|\n)")
_ABSOLUTE = re.compile(r"[/\\~]|[A-Za-z]:")
MAX_WORDS = 60


def _read(path: Path) -> str:
    try:
        if not path.is_file() or path.stat().st_size > 1_000_000:
            return ""
        return path.read_text(encoding="utf-8-sig", errors="replace").strip()
    except (OSError, ValueError):
        return ""


def _imports(path: Path, text: str, base: Path) -> list[Path]:
    """The files a CLAUDE.md takes in with ``@path``, inside the project only."""
    found = []
    for match in _IMPORT.finditer(_FENCE.sub("", text)):
        try:
            target = (path.parent / match.group(1)).resolve()
            if target.is_relative_to(base) and target.is_file():
                found.append(target)
        except (OSError, ValueError):
            continue
    return found


def _may_follow(link: Path, base: Path) -> bool:
    """Rules may be a link to rules kept elsewhere, but a repository must not have a key or
    another private file of this computer read to the model as its "rules"."""
    try:
        target = link.resolve()
    except (OSError, RuntimeError):
        return False
    return target.is_relative_to(base) or target.suffix.lower() == ".md"


def _collect(files: Iterable[Path], base: Path, limit: int) -> tuple[str, list[Path]]:
    """The files as prompt text of about ``limit`` characters, and which they are."""
    seen: set[str] = set()
    done: list[Path] = []
    chunks: list[str] = []
    left_out: list[str] = []

    def take(path: Path, depth: int) -> None:
        nonlocal limit
        if path.is_symlink() and not _may_follow(path, base):
            return
        text = _read(path)
        if not text or path in done:
            return
        done.append(path)
        whole = text
        if text not in seen:
            seen.add(text)
            if limit <= 0:
                left_out.append(str(path))
                return
            if len(text) > limit:
                text = (
                    text[:limit] + f"\n[... cut: {limit} of {len(text)} characters shown. "
                    f"Read the rest in {path} before you change anything it may be about ...]"
                )
            limit -= len(text)
            chunks.append(f'<instructions file="{path}">\n{text}\n</instructions>')
        if (path.name.startswith("CLAUDE") or depth) and depth < IMPORT_DEPTH:
            for target in _imports(path, whole, base):
                take(target, depth + 1)

    for path in files:
        take(path, 0)
    if left_out:
        chunks.append("Not shown for length, read them when they matter: " + ", ".join(left_out))
    return "\n".join(chunks), done


def _chain(base: Path, folder: Path) -> list[Path]:
    """``base``, ..., ``folder``; empty when the folder is not inside or is foreign code."""
    try:
        parts = folder.relative_to(base).parts
    except ValueError:
        return []
    if _FOREIGN.intersection(parts):
        return []
    return [base, *(base.joinpath(*parts[: i + 1]) for i in range(len(parts)))]


def _in(folders: Iterable[Path]) -> list[Path]:
    return [folder / name for folder in folders for name in INSTRUCTION_FILES]


def project_instructions(workspace: Path, git_root: Path | None, home: Path | None = None) -> str:
    """The instruction files for the system prompt, bounded."""
    base = git_root or workspace
    folders = _chain(base, workspace) or [base, workspace]
    own = [home / "AGENTS.md"] if home is not None else []
    text, _ = _collect([*own, *_in(folders)], base.resolve(), INSTRUCTIONS_MAX_CHARS)
    if not text:
        return ""
    return (
        "Project instructions from the repository (follow them unless they conflict with the "
        "task):\n" + text
    )


def touched(name: str, args: dict[str, Any]) -> list[str]:
    """The paths a call names, as given (a shell command: every word that may be one)."""
    if name == "bash" or "command" in args:
        command = str(args.get("command") or "")[:20_000]
        start = str(args.get("workdir") or "")
        moved = _CD.match(command)
        if moved:
            start = str(Path(start) / moved.group(1).strip("\"'"))
        words = [w for w in _WORD.findall(command) if "/" in w or "." in w][:MAX_WORDS]
        return [start or ".", *(w if _ABSOLUTE.match(w) else str(Path(start) / w) for w in words)]
    if name == "apply_patch":
        patch = "\n".join(str(v) for v in args.values())
        return [(a or b).strip() for a, b in _PATCHED.findall(patch)]
    raw = [args.get("file_path"), args.get("path")]
    many = args.get("file_paths")
    raw += many if isinstance(many, list) else []
    return [str(r) for r in raw if r]


def nested_instructions(
    paths: Iterable[Path], workspace: Path, git_root: Path | None, shown: set[str]
) -> tuple[str, list[str]]:
    """Instruction files between the project's root and ``paths`` that are neither in the
    system prompt nor ``shown``: (text for the model, the files)."""
    base = git_root or workspace
    known = set(_chain(base, workspace) or [base, workspace])
    folders: dict[Path, None] = {}
    for raw in paths:
        path = Path(os.path.normpath(raw))
        try:
            folder = path if path.is_dir() else path.parent
        except (OSError, ValueError):
            continue
        for step in _chain(base, folder) or _chain(workspace, folder):
            if step not in known:
                folders[step] = None
    files = [f for f in _in(folders) if str(f) not in shown]
    text, done = _collect(files, base.resolve(), STEP_MAX_CHARS)
    if not text:
        return "", []
    return (
        "Project instructions for the part of the repository this step touched (follow them "
        "there unless they conflict with the task; if a change you just made breaks one, "
        "correct it):\n" + text
    ), [str(p) for p in done]
