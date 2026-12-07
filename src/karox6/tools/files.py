"""The one place that knows which files the agent has seen and changed.

* ``observe`` records the on-disk version (mtime, size) after a read or a write by a
  tool. ``write`` refuses to replace an existing file the agent has not seen, or one that
  changed on disk since it was seen (a formatter, a shell command) — the agent would be
  overwriting from a stale picture. ``edit`` needs neither when ``old_string`` matches
  exactly: the exact text proves the agent knows what it replaces; a fuzzy match on an
  unread or changed file is refused.
* ``changed_files`` answers "what did this session change": ``git status`` when the
  workspace is a git repository (covers shell edits too), plus every path a file tool
  wrote. There is no second bookkeeping anywhere else.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(slots=True)
class FileTracker:
    workspace: Path
    ignore: tuple[str, ...] = ()  # workspace-relative dirs never reported (KaroX's own home)
    _seen: dict[str, tuple[int, int]] = field(default_factory=dict)
    _read: set[str] = field(default_factory=set)
    _written: set[str] = field(default_factory=set)
    _git_baseline: set[str] | None = None
    _in_git: bool = False
    start_head: str | None = None

    def __post_init__(self) -> None:
        status = _git_status(self.workspace)
        if status is not None:
            self._in_git = True
            self._git_baseline, self.start_head = status

    @property
    def git_base(self) -> str | None:
        """Git revision to diff against: start HEAD in a git repo (None if unborn at
        start), or ``'HEAD'`` outside git."""
        if not self._in_git:
            return "HEAD"
        return self.start_head

    @staticmethod
    def _key(path: Path) -> str:
        return os.path.normcase(str(path))

    def observe(self, path: Path) -> None:
        try:
            st = path.stat()
        except OSError:
            self._seen.pop(self._key(path), None)
            return
        self._seen[self._key(path)] = (st.st_mtime_ns, st.st_size)

    def record_read(self, path: Path) -> None:
        """Record that ``path`` was read (tracks first-time reads per session)."""
        self._read.add(self._key(path))

    @property
    def read_count(self) -> int:
        """Number of distinct files read in this session."""
        return len(self._read)

    def record_write(self, path: Path, *, observe: bool = True) -> None:
        """``observe=False``: the tool changed a file it has no full picture of (an edit of
        an unread or changed file), so a later ``write`` still has to read it first."""
        self._written.add(str(path))
        if observe:
            self.observe(path)

    def seen(self, path: Path) -> bool:
        return self._key(path) in self._seen

    def check_fresh(self, path: Path, *, require_seen: bool = True) -> str | None:
        """Error text when an existing file must be (re)read before it is changed.

        ``require_seen=False`` (edit) lets a never-read file through: an exact, unique
        ``old_string`` match already proves the agent knows the text it replaces.
        """
        if not path.exists():
            return None
        seen = self._seen.get(self._key(path))
        if seen is None:
            if not require_seen:
                return None
            return f"{path} has not been read in this session. Read it first, then retry."
        try:
            st = path.stat()
        except OSError as exc:
            return f"cannot stat {path}: {exc}"
        if (st.st_mtime_ns, st.st_size) != seen:
            return f"{path} changed on disk since it was last read. Read it again, then retry."
        return None

    def changed_files(self) -> list[str]:
        """Workspace-relative paths changed during the session (sorted)."""
        out: set[str] = set()
        status = _git_status(self.workspace)
        if status is not None:
            now, head = status
            baseline = self._git_baseline or set()
            out |= now - baseline
            # A file that was already dirty and was written by a tool also counts.
            out |= {p for p in now & baseline if self._was_written(p)}
            if self._in_git and head != self.start_head:
                out |= _git_committed(self.workspace, self.start_head, head)
        for raw in self._written:
            path = Path(raw)
            try:
                out.add(path.relative_to(self.workspace).as_posix())
            except ValueError:
                out.add(path.as_posix())
        ignore = tuple(d.replace("\\", "/").strip("/") for d in self.ignore if d)
        return sorted(
            p
            for p in out
            if not is_generated(p)
            and not any(
                p.replace("\\", "/") == d or p.replace("\\", "/").startswith(d + "/")
                for d in ignore
            )
        )

    def _was_written(self, rel: str) -> bool:
        target = os.path.normcase(str(self.workspace / rel))
        return any(os.path.normcase(w) == target for w in self._written)


GENERATED_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def is_generated(path: str) -> bool:
    """Interpreter/tool caches: never reported as changes of the session."""
    parts = path.replace("\\", "/").split("/")
    return path.endswith((".pyc", ".pyo")) or any(part in GENERATED_DIRS for part in parts)


def _git_status(workspace: Path) -> tuple[set[str], str | None] | None:
    """Return ``(dirty_paths, head_oid)`` (``head_oid`` is None before the first commit),
    or ``None`` outside a git repository or on error."""
    try:
        proc = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "status",
                "--porcelain=v2",
                "--branch",
                "-z",
                "--untracked-files=all",
            ],
            cwd=workspace,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    tokens = proc.stdout.decode("utf-8", "replace").split("\0")
    out: set[str] = set()
    head: str | None = None
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if not entry:
            continue
        if entry.startswith("# branch.oid "):
            oid = entry[len("# branch.oid ") :].strip()
            head = None if not oid or oid == "(initial)" else oid
        elif entry.startswith("1 "):
            parts = entry.split(" ", 8)
            if len(parts) == 9:
                out.add(parts[8])
        elif entry.startswith("2 "):
            parts = entry.split(" ", 9)
            orig = tokens[i] if i < len(tokens) else ""
            if i < len(tokens):
                i += 1
            if len(parts) == 10:
                out.add(parts[9])
            if orig:
                out.add(orig)
        elif entry.startswith("u "):
            parts = entry.split(" ", 10)
            if len(parts) == 11:
                out.add(parts[10])
        elif entry.startswith("? "):
            out.add(entry[2:])
    return out, head


def _git_dirty(workspace: Path) -> set[str] | None:
    """Paths git reports as modified/added/deleted/untracked, or None outside a repo."""
    status = _git_status(workspace)
    return None if status is None else status[0]


def _git_committed(workspace: Path, start_head: str | None, current_head: str | None) -> set[str]:
    """Paths changed in commits between ``start_head`` and ``current_head``."""
    if current_head == start_head or current_head is None:
        return set()
    if start_head is None:
        cmd = [
            "git",
            "-c",
            "core.fsmonitor=false",
            "ls-tree",
            "-r",
            "--name-only",
            "-z",
            current_head,
        ]
    else:
        cmd = [
            "git",
            "-c",
            "core.fsmonitor=false",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-only",
            "--no-renames",
            "-z",
            start_head,
            current_head,
        ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=workspace,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode != 0:
        return set()
    return {p for p in proc.stdout.decode("utf-8", "replace").split("\0") if p}
