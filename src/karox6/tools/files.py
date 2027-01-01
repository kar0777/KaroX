"""The one place that knows which files the agent has seen and changed.

* ``observe`` records the on-disk version (mtime, size) after a read or a write by a
  tool. ``write`` refuses to replace an existing file the agent has not seen, or one that
  changed on disk since it was seen (a formatter, a shell command) — the agent would be
  overwriting from a stale picture. A short one that git has is replaced and then shown.
  ``edit`` needs neither when ``old_string`` matches
  exactly: the exact text proves the agent knows what it replaces; a fuzzy match on an
  unread or changed file is refused.
* ``changed_files`` answers "what did this session change": ``git status`` when the
  workspace is a git repository (covers shell edits too), plus every path a file tool
  wrote. There is no second bookkeeping anywhere else.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

MAX_DIRTY = 2_000  # files changed before the run that are watched: 60,000 took a second


@dataclass(slots=True)
class FileTracker:
    workspace: Path
    ignore: tuple[str, ...] = ()  # workspace-relative dirs never reported (KaroX's own home)
    _seen: dict[str, tuple[int, int]] = field(default_factory=dict)
    _read: set[str] = field(default_factory=set)
    _written: set[str] = field(default_factory=set)
    _git_baseline: set[str] | None = None
    _dirty: dict[str, tuple[int, int] | None] = field(default_factory=dict)
    _in_git: bool = False
    start_head: str | None = None
    _repo: Path = field(init=False)

    def __post_init__(self) -> None:
        self._repo = repo_root(self.workspace)
        status = self._git_status()
        if status is not None:
            self._in_git = True
            self._git_baseline, self.start_head = status
            if len(self._git_baseline) <= MAX_DIRTY:
                self._dirty = {rel: self._state(rel) for rel in self._git_baseline}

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

    def observe(self, path: Path, st: os.stat_result | None = None) -> None:
        """``path`` is known as it is now, or as it was at ``st`` (taken before a read:
        a change during the read is then noticed)."""
        try:
            st = st or path.stat()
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

    def in_git(self, path: Path) -> bool:
        """Git has ``path`` exactly as it is now: nothing is lost with it."""
        if not self._in_git or path.is_symlink() or not path.is_file():
            return False  # of a link git has only where it leads
        place = ("--", f":(literal){path}")
        try:
            # "H": not one of the files git was told not to look at (assume-unchanged).
            listed = _git_once(self._repo, ("ls-files", "-v", *place), 5.0) or b""
            changed = _git_once(self._repo, ("status", "--porcelain", *place), 5.0)
            return listed.startswith(b"H ") and changed == b""
        except subprocess.TimeoutExpired:
            return False

    def changed_files(self) -> list[str]:
        """Workspace-relative paths changed during the session (sorted)."""
        out: set[str] = set()
        status = self._git_status()
        if status is not None:
            now, head = status
            baseline = self._git_baseline or set()
            out |= now - baseline
            # A file that was already dirty and was changed again also counts.
            out |= {
                p
                for p in now & baseline
                if self._was_written(p) or (p in self._dirty and self._state(p) != self._dirty[p])
            }
            # One that is clean or gone now, but not as the session found it.
            out |= {p for p in self._dirty.keys() - now if self._state(p) != self._dirty[p]}
            if self._in_git and head != self.start_head:
                out |= self._ours(_git_committed(self.workspace, self.start_head, head))
        for raw in self._written:
            path = Path(raw)
            try:
                out.add(path.relative_to(self.workspace).as_posix())
            except ValueError:
                out.add(path.as_posix())
        return sorted(p for p in out if not is_ignored(p, self.ignore))

    def _state(self, rel: str) -> tuple[int, int] | None:
        try:
            st = (self.workspace / rel).stat()
        except (OSError, ValueError):
            return None
        return st.st_mtime_ns, st.st_size

    def _git_status(self) -> tuple[set[str], str | None] | None:
        """``(dirty paths, HEAD)`` (None before the first commit), or None outside a git
        repository or on error."""
        try:
            out = git_status(self._repo, lambda args, limit: _git_once(self._repo, args, limit))
        except subprocess.TimeoutExpired:
            return None
        if out is None:
            return None
        items, head = parse_status(out)
        return self._ours({p for item in items for p in (item.path, item.origin) if p}), head

    def _ours(self, paths: set[str]) -> set[str]:
        """Git names files from the repository's root; the workspace may be a folder in
        it: relative to the workspace, or absolute when outside it (as for tools' files)."""
        if self._repo == self.workspace:
            return paths
        inside = self.workspace.relative_to(self._repo).as_posix() + "/"
        cut = len(inside)
        return {
            p[cut:]
            if os.path.normcase(p[:cut]) == os.path.normcase(inside)
            else (self._repo / p).as_posix()
            for p in paths
        }

    def _was_written(self, rel: str) -> bool:
        target = os.path.normcase(str(self.workspace / rel))
        return any(os.path.normcase(w) == target for w in self._written)


GENERATED_DIRS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"})


def is_generated(path: str) -> bool:
    """Interpreter/tool caches: never reported as changes of the session."""
    parts = path.replace("\\", "/").split("/")
    return path.endswith((".pyc", ".pyo")) or any(part in GENERATED_DIRS for part in parts)


def norm_path(path: str) -> str:
    return path.replace("\\", "/").strip("/")


def is_ignored(path: str, ignore: tuple[str, ...]) -> bool:
    """A cache, or a path in one of the ``ignore`` folders."""
    norm = norm_path(path)
    folders = [norm_path(folder) for folder in ignore]
    return is_generated(norm) or any(d and f"{norm}/".startswith(f"{d}/") for d in folders)


def repo_root(workspace: Path) -> Path:
    """The folder git names files from: where ``.git`` is, else ``workspace``."""
    return next((p for p in (workspace, *workspace.parents) if (p / ".git").exists()), workspace)


STATUS = ("status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all")
STATUS_TIMEOUT_S = 20.0
QUICK_STATUS_S = 2.0  # a first status slower than this is looked into (heavy_folders)
FOLDER_FILES = 1_000  # an untracked folder with more entries is heavy
UNTRACKED_FILES = 3_000  # and the largest ones are while all have more than this together
_heavy: dict[str, tuple[str, ...]] = {}  # by repository: its heavy untracked folders


def git_status(repo: Path, run: Callable[[tuple[str, ...], float], bytes | None]) -> bytes | None:
    """The output of STATUS in ``repo``; ``run`` is given git's arguments and a time limit
    (TimeoutExpired past it). It names every untracked file, so data, logs or packages that
    nobody put into .gitignore made it slow (292,000 files: 26 s, several times a turn).
    Such folders are found once and left out from then on: what a shell command changes in
    them is not reported (what KaroX's own tools write there is)."""
    key = os.path.normcase(str(repo))
    if key not in _heavy:
        try:
            return run(STATUS, QUICK_STATUS_S)
        except subprocess.TimeoutExpired:
            _heavy[key] = _heavy_folders(repo, run)
    return run((*STATUS, *without_heavy(repo)), STATUS_TIMEOUT_S)


def heavy_folders(repo: Path) -> tuple[str, ...]:
    """The untracked folders of ``repo`` found to be too large to list."""
    return _heavy.get(os.path.normcase(str(repo)), ())


def without_heavy(repo: Path) -> list[str]:
    """Arguments that keep them out of a git listing made at the root of ``repo``."""
    return leaving_out(heavy_folders(repo))


def leaving_out(folders: Iterable[str]) -> list[str]:
    """Arguments that keep ``folders`` (relative to where git runs) out of its listing."""
    exclude = [f":(exclude,literal){folder}" for folder in folders]
    return ["--", ".", *exclude] if exclude else []


def _heavy_folders(
    repo: Path, run: Callable[[tuple[str, ...], float], bytes | None]
) -> tuple[str, ...]:
    out = run(("status", "--porcelain", "-z", "--untracked-files=normal"), STATUS_TIMEOUT_S)
    if out is None:
        return ()
    entries = out.decode("utf-8", "replace").split("\0")
    folders = [e[3:-1] for e in entries if e.startswith("?? ") and e.endswith("/")]
    sizes = sorted((_entries(repo / folder), folder) for folder in folders)
    heavy, total = [], 0
    for size, folder in sizes:
        total += size
        if size > FOLDER_FILES or total > UNTRACKED_FILES:
            heavy.append(folder)
    return tuple(heavy)


def _entries(folder: Path) -> int:
    """How many files and folders are below ``folder``, counted to just over the limit."""
    count = 0
    for _, dirs, files in os.walk(folder):
        count += len(dirs) + len(files)
        if count > FOLDER_FILES:
            break
    return count


@dataclass(frozen=True, slots=True)
class StatusItem:
    path: str
    tracked: bool = False
    xy: str = "??"
    sub: str = "N..."
    head_oid: str = ""
    index_oid: str = ""
    origin: str = ""  # a renamed file's earlier path


def parse_status(data: bytes) -> tuple[list[StatusItem], str | None]:
    """The entries of ``git status`` run with STATUS, and HEAD (None before the first
    commit)."""
    tokens = iter(data.decode("utf-8", "replace").split("\0"))
    items: list[StatusItem] = []
    head: str | None = None
    fields = {"1": 9, "2": 10, "u": 11}  # by the kind of entry; the path is the last one
    for entry in tokens:
        if entry.startswith("# branch.oid "):
            oid = entry.removeprefix("# branch.oid ").strip()
            head = None if oid in ("", "(initial)") else oid
        elif entry.startswith("? "):
            items.append(StatusItem(entry[2:]))
        elif count := fields.get(entry[:2].strip()):
            origin = next(tokens, "") if entry[0] == "2" else ""
            parts = entry.split(" ", count - 1)
            if len(parts) == count:
                first = 7 if entry[0] == "u" else 6  # the object ids follow the modes
                xy, sub, ours, theirs = *parts[1:3], *parts[first : first + 2]
                items.append(StatusItem(parts[-1], True, xy, sub, ours, theirs, origin))
    return items, head


def _git_committed(workspace: Path, start_head: str | None, current_head: str | None) -> set[str]:
    """Paths changed in commits between ``start_head`` and ``current_head``."""
    if current_head == start_head or current_head is None:
        return set()
    if start_head is None:
        args = ["ls-tree", "-r", "--full-tree", "--name-only", "-z", current_head]
    else:
        args = ["diff", "--no-ext-diff", "--no-textconv", "--name-only", "--no-renames", "-z"]
        args += [start_head, current_head]
    out = _git(workspace, *args) or b""
    return {p for p in out.decode("utf-8", "replace").split("\0") if p}


def _git(workspace: Path, *args: str) -> bytes | None:
    try:
        return _git_once(workspace, args, 20)
    except subprocess.TimeoutExpired:
        return None


def _git_once(workspace: Path, args: tuple[str, ...], limit: float) -> bytes | None:
    try:
        proc = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", *args],
            cwd=workspace,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=limit,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None
