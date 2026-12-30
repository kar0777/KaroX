"""Repeat-call guard and no-progress wrap-up guard.

Repeat-call guard is a port of DSH's repeat-tool-reminder (MIT, see THIRD_PARTY_NOTICES.md):
a run of consecutive identical calls (same tool, same canonical arguments) gets an advisory
reminder at 3, 5 and 8 repeats. KaroX adds one hard stop (default 20) so a stuck model
cannot burn the whole budget.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from karox6.lifetime import Job
from karox6.tools.files import (
    StatusItem,
    git_status,
    is_ignored,
    norm_path,
    parse_status,
    repo_root,
)
from karox6.tools.proc import kill_tree

FIRST_REMINDER = (
    "You are repeating the exact same tool call with identical arguments. Carefully analyze the "
    "previous result before calling again: if the task is not complete, try a different approach "
    "or different arguments instead of repeating the call."
)
REPEAT_REMINDER = (
    "Repeated tool call detected:\n- tool: {tool}\n- consecutive_calls: {count}\n"
    "- arguments: {arguments}\nThe repeated calls are not making progress. Do not call this tool "
    "with these exact arguments again. Inspect the latest result and choose a different action, "
    "different arguments, or finish the task if enough evidence has been gathered."
)
PREVIEW_CHARS = 500


def canonical_arguments(raw: str) -> str:
    try:
        value: Any = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return raw.strip()
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


@dataclass(slots=True)
class LoopGuard:
    thresholds: tuple[int, ...] = (3, 5, 8)
    hard_stop: int = 20
    _key: tuple[str, str] | None = None
    _count: int = 0
    _pending: list[str] = field(default_factory=list)

    def observe_step(self, calls: list[tuple[str, str]]) -> bool:
        """Record the calls of one reply. Several different ones count as one call, so that
        a reply repeated as a whole is noticed too."""
        same = [(name, canonical_arguments(raw)) for name, raw in calls]
        if len(set(same)) > 1:
            names = " + ".join(name for name, _ in same)
            return self.observe(names, " ".join(arguments for _, arguments in same))
        return any([self.observe(name, raw) for name, raw in calls])

    def observe(self, tool: str, raw_arguments: str) -> bool:
        """Record one executed call. Returns True when the hard stop is reached."""
        canonical = canonical_arguments(raw_arguments)
        key = (tool, canonical)
        if key == self._key:
            self._count += 1
        else:
            self._key, self._count = key, 1
        if self._count == self.thresholds[0]:
            self._pending.append(FIRST_REMINDER)
        elif self._count in self.thresholds[1:]:
            preview = canonical
            if len(preview) > PREVIEW_CHARS:
                extra = len(preview) - PREVIEW_CHARS
                preview = preview[:PREVIEW_CHARS] + f"… (+{extra} more chars)"
            self._pending.append(
                REPEAT_REMINDER.format(tool=tool, count=self._count, arguments=preview)
            )
        return self.hard_stop > 0 and self._count >= self.hard_stop

    def take_reminders(self) -> list[str]:
        out, self._pending = self._pending, []
        return out

    def reset(self) -> None:
        self._key, self._count = None, 0
        self._pending.clear()


NO_PROGRESS_NOTICE = (
    "Stop exploring and commit to the best conclusion supported by the evidence you "
    "already have. Make a change only if the user's task asks for changes; for a read-only "
    "or analysis task, change nothing. Run verification if it is relevant, then finish with "
    "a short summary of what is resolved and what remains unresolved."
)


# Programs that only look at files or filter text. A shell step counts as exploration when
# every program of its pipeline is one of these and nothing is written.


_MAX_CONTENT_HASH_BYTES = 65_536
_MAX_UNTRACKED_CONTENT_HASH = 100
_MAX_SUBMODULE_DEPTH = 3


_EXPLORATION_TOKEN_CEILING_MULTIPLIER = 4


@dataclass(slots=True)
class ProgressGuard:
    """Detect prolonged stalls (no workspace diff change and no exploration through a
    first-time file read or new successful shell command) and emit a single wrap-up notice.
    The normal token branch applies the same stall test to runs that burn excessive output
    tokens; a much higher token ceiling fires even while exploration continues."""

    min_step: int = 12
    stall_steps: int = 10
    token_threshold: int = 60_000
    token_no_diff_steps: int = 8
    _last_hash: str | None = None
    _last_read_count: int = 0
    _no_diff: int = 0
    _no_progress: int = 0
    _tokens_at_last_diff: int = 0
    _fired: bool = False
    _seen_commands: set[str] = field(default_factory=set)
    _new_commands: int = 0

    def reset(
        self,
        initial_hash: str,
        initial_read_count: int = 0,
        initial_output_tokens: int = 0,
    ) -> None:
        self._last_hash = initial_hash
        self._last_read_count = initial_read_count
        self._no_diff = 0
        self._no_progress = 0
        self._tokens_at_last_diff = initial_output_tokens
        self._fired = False
        self._seen_commands = set()
        self._new_commands = 0

    def note_command(self, command: str, *, success: bool = True) -> None:
        """Record a successful shell command; one not run before counts as progress (agents
        that read and search through the shell explore with new commands, not the read tool).
        Failed commands are not remembered: when one later succeeds, it is new evidence."""
        if not success:
            return
        normalized = " ".join(command.split())
        key = hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()
        if normalized and key not in self._seen_commands:
            self._seen_commands.add(key)
            self._new_commands += 1

    def observe(
        self,
        step: int,
        diff_hash: str,
        read_count: int,
        cumulative_output_tokens: int,
    ) -> str | None:
        """Record one completed step. Returns ``NO_PROGRESS_NOTICE`` at most once per run."""
        if self._fired:
            return None
        diff_changed = self._last_hash is not None and diff_hash != self._last_hash
        new_file_read = read_count > self._last_read_count or self._new_commands > 0
        self._new_commands = 0
        self._last_hash = diff_hash
        self._last_read_count = read_count
        if diff_changed:
            self._no_diff = 0
            self._tokens_at_last_diff = cumulative_output_tokens
        else:
            self._no_diff += 1
        if diff_changed or new_file_read:
            self._no_progress = 0
        else:
            self._no_progress += 1
        tokens_since_diff = cumulative_output_tokens - self._tokens_at_last_diff
        stalled = step >= self.min_step and self._no_progress >= self.stall_steps
        over_tokens = (
            step >= self.min_step
            and tokens_since_diff > self.token_threshold
            and self._no_diff >= self.token_no_diff_steps
            and self._no_progress >= self.token_no_diff_steps
        )
        over_ceiling = (
            tokens_since_diff > self.token_threshold * _EXPLORATION_TOKEN_CEILING_MULTIPLIER
        )
        if stalled or over_tokens or over_ceiling:
            self._fired = True
            return NO_PROGRESS_NOTICE
        return None


# -- process-tree-safe git execution ------------------------------------------------------


def _run_git(
    workspace: Path, *args: str, timeout: float = 20.0
) -> subprocess.CompletedProcess[bytes] | None:
    """Run git with optional locks disabled, fsmonitor off, and process-tree-safe timeout.

    Raises ``subprocess.TimeoutExpired`` on timeout (after killing the entire process tree)
    so callers can disable the progress guard. Returns ``None`` on other OS/subprocess errors.
    """
    cmd = ["git", "-c", "core.fsmonitor=false", *args]
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    popen_kwargs: dict[str, Any] = {}
    job: Job | None = None
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=workspace,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **popen_kwargs,
        )
        job = Job.holding(proc.pid)
        stdout, stderr = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        if proc is not None:
            if sys.platform == "win32":
                if job is not None:
                    job.close()
                else:
                    kill_tree(proc.pid)
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    with contextlib.suppress(OSError):
                        proc.kill()
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    with contextlib.suppress(OSError):
                        pipe.close()
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                proc.wait(timeout=2.0)
        raise
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        if job is not None:
            job.close()


# -- porcelain v2 snapshot and workspace monitor ------------------------------------------


def _filter_paths(paths: Iterable[str], ignore: tuple[str, ...]) -> list[str]:
    return sorted({norm_path(p) for p in paths if p and not is_ignored(p, ignore)})


@dataclass(frozen=True, slots=True)
class _EntryState:
    tracked: bool
    xy: str
    head_oid: str
    index_oid: str
    size: int
    mtime_ns: int
    blob: str | None = None


def _stat_entry(root: Path, rel: str, item: StatusItem, *, hash_content: bool) -> _EntryState:
    path = root / rel
    try:
        st = path.lstat()
        size, mtime_ns = st.st_size, st.st_mtime_ns
        blob: str | None = None
        if hash_content and stat.S_ISREG(st.st_mode) and size <= _MAX_CONTENT_HASH_BYTES:
            blob = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        size, mtime_ns, blob = -1, -1, None
    return _EntryState(
        tracked=item.tracked,
        xy=item.xy,
        head_oid=item.head_oid,
        index_oid=item.index_oid,
        size=size,
        mtime_ns=mtime_ns,
        blob=blob,
    )


def _git_snapshot(
    root: Path,
    ignore: tuple[str, ...],
    *,
    prefix: str = "",
    depth: int = 0,
) -> tuple[dict[str, _EntryState], str | None] | None:

    def run(args: tuple[str, ...], limit: float) -> bytes | None:
        proc = _run_git(root, *args, timeout=limit)
        return proc.stdout if proc is not None and proc.returncode == 0 else None

    out = git_status(root, run)
    if out is None:
        return None
    items, head = parse_status(out)
    untracked_count = sum(1 for it in items if not it.tracked)
    hash_untracked = untracked_count <= _MAX_UNTRACKED_CONTENT_HASH
    entries: dict[str, _EntryState] = {}
    for item in items:
        rel = norm_path(item.path)
        full_rel = f"{prefix}/{rel}" if prefix else rel
        if not full_rel or is_ignored(full_rel, ignore):
            continue
        if item.sub.startswith("S") and depth < _MAX_SUBMODULE_DEPTH:
            sub_dirty = len(item.sub) >= 4 and (item.sub[2] == "M" or item.sub[3] == "U")
            sub_commit = len(item.sub) >= 2 and item.sub[1] == "C"
            child_entries: dict[str, _EntryState] | None = None
            if sub_dirty:
                child_snap = _git_snapshot(root / rel, ignore, prefix=full_rel, depth=depth + 1)
                if child_snap is not None:
                    child_entries = child_snap[0]
                    entries.update(child_entries)
            if sub_commit or (not sub_dirty) or (child_entries is None):
                sub_head = _run_git(root / rel, "rev-parse", "HEAD") if sub_commit else None
                sub_blob = (
                    sub_head.stdout.decode("ascii", "replace").strip()
                    if sub_head is not None and sub_head.returncode == 0
                    else None
                )
                entries[full_rel] = _EntryState(
                    tracked=item.tracked,
                    xy=item.xy,
                    head_oid=item.head_oid,
                    index_oid=item.index_oid,
                    size=0,
                    mtime_ns=0,
                    blob=sub_blob,
                )
            continue
        entries[full_rel] = _stat_entry(
            root,
            rel,
            item,
            hash_content=item.tracked or hash_untracked,
        )
    return entries, head


def _hash_snapshot(entries: dict[str, _EntryState], head: str | None = None) -> str:
    hasher = hashlib.sha256()
    hasher.update(b"git\0")
    hasher.update((head or "").encode("ascii", "replace"))
    hasher.update(b"\0")
    for path in sorted(entries):
        e = entries[path]
        hasher.update(path.encode("utf-8", "replace"))
        hasher.update(b"\0")
        hasher.update(
            f"{int(e.tracked)}:{e.xy}:{e.head_oid}:{e.index_oid}:"
            f"{e.size}:{e.mtime_ns}:{e.blob or ''}".encode("ascii", "replace")
        )
        hasher.update(b"\0")
    return hasher.hexdigest()


def _hash_nogit(
    workspace: Path,
    ignore: tuple[str, ...],
    fallback_files: Callable[[], list[str]] | None,
) -> str:
    hasher = hashlib.sha256()
    hasher.update(b"nogit\0")
    files = _filter_paths(fallback_files() if fallback_files is not None else (), ignore)
    hash_content = len(files) <= _MAX_UNTRACKED_CONTENT_HASH
    for rel in files:
        hasher.update(rel.encode("utf-8", "replace"))
        hasher.update(b"\0")
        path = workspace / rel
        try:
            st = path.lstat()
            blob = (
                hashlib.sha256(path.read_bytes()).hexdigest()
                if hash_content
                and stat.S_ISREG(st.st_mode)
                and st.st_size <= _MAX_CONTENT_HASH_BYTES
                else ""
            )
            hasher.update(f"{st.st_size}:{st.st_mtime_ns}:{blob}".encode("ascii"))
        except OSError:
            pass
        hasher.update(b"\0")
    return hasher.hexdigest()


@dataclass(slots=True)
class WorkspaceMonitor:
    """Per-run workspace snapshot and diff-hash tracker.

    Decides ``in_git`` once at ``initialize()``, uses one ``git status --porcelain=v2 -z``
    call per check (recursing into dirty submodules), keeps the previous hash on transient
    git failures, and disables itself after a git timeout.
    """

    workspace: Path
    ignore: tuple[str, ...] = ()
    fallback_files: Callable[[], list[str]] | None = None
    in_git: bool = False
    disabled: bool = False
    _last_hash: str = ""

    def _snapshot(self) -> tuple[dict[str, _EntryState], str | None] | None:
        """Of the whole repository, also when the workspace is a folder in it."""
        repo = repo_root(self.workspace)
        inside = self.workspace.relative_to(repo)
        ignore = tuple((inside / norm_path(d)).as_posix() for d in self.ignore if d)
        return _git_snapshot(repo, ignore)

    def initialize(self) -> str:
        """The workspace hash at the start of the run (one git call; decides ``in_git``)."""
        try:
            snapshot = self._snapshot()
        except subprocess.TimeoutExpired:
            self.in_git = self.disabled = True
            self._last_hash = ""
            return self._last_hash
        self.in_git = snapshot is not None
        if snapshot is not None:
            self._last_hash = _hash_snapshot(*snapshot)
        else:
            self._last_hash = _hash_nogit(self.workspace, self.ignore, self.fallback_files)
        return self._last_hash

    def diff_hash(self) -> str:
        """Current workspace hash. Keeps the previous hash on failure; disables on timeout."""
        if self.disabled:
            return self._last_hash
        if not self.in_git:
            self._last_hash = _hash_nogit(self.workspace, self.ignore, self.fallback_files)
            return self._last_hash
        try:
            snapshot = self._snapshot()
        except subprocess.TimeoutExpired:
            self.disabled = True
            return self._last_hash
        if snapshot is not None:
            self._last_hash = _hash_snapshot(*snapshot)
        return self._last_hash
