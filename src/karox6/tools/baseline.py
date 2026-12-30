"""The code as the session found it, for ``final_check``.

The session records it when it starts (a git commit object; the work tree is not touched).
The first check that needs it extracts it into the session directory, and the interpreter's own
import paths into the project are pointed at that copy."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from karox6.tools.base import msys_to_windows
from karox6.tools.files import without_heavy
from karox6.tools.proc import ProcessRun, kill_tree
from karox6.tools.shell import ShellInfo, shell_env

# The user's pytest options that select, stop, report or parallelise a run: final_check names
# its tests itself and reads its own report. Every other option (`-c ci.ini`, `-o x=y`,
# `-p plugin`, `--reactor=none`) can change an outcome and is passed on.
DROP_OPTIONS = {
    "-k", "-m", "-x", "-q", "-v", "-s", "-l", "-n", "-r", "--exitfirst", "--maxfail",
    "--lf", "--last-failed", "--ff", "--failed-first", "--nf", "--new-first", "--sw",
    "--stepwise", "--stepwise-skip", "--tb", "--verbose", "--quiet", "--deselect", "--ignore",
    "--ignore-glob", "--co", "--collect-only", "--junitxml", "--junit-xml", "--durations",
    "--durations-min", "--numprocesses", "--dist", "--color", "--code-highlight", "--pdb",
    "--trace", "--html", "--json-report", "--json-report-file", "--basetemp", "--cache-clear",
    "--log-file", "--capture", "--no-header", "--no-summary", "--showlocals", "--report-log",
    "--result-log", "--maxprocesses", "--looponfail", "-f",
}  # fmt: skip
TAKES_VALUE = {
    "-k", "-m", "-p", "-c", "-o", "-n", "-W", "-r", "--tb", "--maxfail", "--deselect",
    "--ignore", "--ignore-glob", "--rootdir", "--confcutdir", "--basetemp", "--junitxml",
    "--junit-xml", "--cov-report", "--cov-config", "--durations", "--durations-min", "--dist",
    "--numprocesses", "--color", "--capture", "--import-mode", "--log-level", "--log-file",
    "--log-cli-level", "--timeout", "--ds", "--override-ini", "--config-file", "--html",
    "--json-report-file", "--report-log", "--maxprocesses", "--pythonwarnings",
}  # fmt: skip


SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".nox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".hypothesis",
    ".cache",
}
MAX_COPY_BYTES = 300 * 1024 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
# Where the interpreter imports project code from: sys.path, plus the package directories that
# setuptools' editable finders map (they are not on sys.path).
IMPORT_PATHS = r"""
import ast, glob, os, re, site, sys
out = list(sys.path)
dirs = list(getattr(site, "getsitepackages", lambda: [])()) + [site.getusersitepackages()]
for d in dirs:
    for f in glob.glob(os.path.join(d, "__editable___*finder.py")):
        try:
            m = re.search(r"^MAPPING[^=]*=\s*(\{.*?\})\s*$", open(f).read(), re.M | re.S)
            for name, p in ast.literal_eval(m.group(1)).items():
                for _ in name.split("."):  # `kfp.kubernetes` is imported from two levels up
                    p = os.path.dirname(p)
                out.append(p)
        except Exception:
            pass
print("\n".join(p for p in out if p))
"""


WAIT_S = 5.0  # for the snapshot, from its start; a repository that takes longer goes without


class Stop:
    """Lets another thread end the listing of files, and start no further git command. The
    others are left to end by themselves: `git stash create` holds a lock on the index, which
    would stay behind and block the user's own git."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reading: subprocess.Popen[bytes] | None = None
        self.stopped = False

    def run(self, command: list[str], root: Path) -> subprocess.CompletedProcess[bytes] | None:
        # a file, not a pipe: on Windows `git` is a wrapper, and the real one, which lives a
        # little longer, would keep the pipe open
        with tempfile.TemporaryFile() as out:
            with self._lock:
                if self.stopped:
                    return None
                null = subprocess.DEVNULL
                process = subprocess.Popen(command, cwd=root, stdin=null, stdout=out, stderr=null)
                self._reading = process if command[1] == "ls-files" else None
            code = process.wait()
            with self._lock:
                self._reading = None
                if self.stopped:
                    return None
            out.seek(0)
            return subprocess.CompletedProcess(command, code, out.read())

    def stop(self) -> None:
        with self._lock:
            self.stopped = True
            if self._reading is not None and self._reading.poll() is None:
                if os.name == "nt":
                    kill_tree(self._reading.pid)
                else:
                    self._reading.kill()


class Snapshotting:
    """The snapshot, taken beside the first request to the model: listing the files of a large
    repository took 8 to 30 s, which nobody should wait for. Whatever may change a file waits
    for it, up to ``WAIT_S`` from the start."""

    def __init__(self, workspace: Path, session_dir: Path, shell: ShellInfo) -> None:
        self._stop = Stop()
        self._until = time.monotonic() + WAIT_S
        self._work = asyncio.ensure_future(
            asyncio.to_thread(Baseline.snapshot, workspace, session_dir, shell, self._stop)
        )

    async def result(self) -> Baseline | None:
        await asyncio.wait({self._work}, timeout=max(0.0, self._until - time.monotonic()))
        if self._work.done():
            return self._work.result()
        await self.cancel()
        return None

    async def cancel(self) -> None:
        await asyncio.to_thread(self._stop.stop)
        await asyncio.gather(self._work, return_exceptions=True)


def _git(
    root: Path, *args: str, timeout: float = 30, stop: Stop | None = None
) -> subprocess.CompletedProcess[bytes] | None:
    try:
        if stop is not None:
            return stop.run(["git", *args], root)
        return subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _inside(path: Path, root: Path) -> Path | None:
    try:
        return path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return None


@dataclass(slots=True)
class Baseline:
    root: Path  # repository top level
    workspace: Path
    rev: str  # commit object holding the code as the session found it
    session_dir: Path
    shell: ShellInfo
    tree: Path | None = None
    broken: bool = False  # extraction failed once: stay quiet for the rest of the session
    # (directory the ids are relative to, node id) -> pass | fail | absent | skip | unknown
    # (kind of run, test) -> its outcome on the original code
    results: dict[tuple[str, str], str] = field(default_factory=dict)
    import_dirs: dict[str, list[str]] = field(default_factory=dict)  # python -> project dirs
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _extracting: asyncio.Future[Path | None] | None = None
    _round: int = 0  # raised by ``drop_tree``: an extraction from before it does not count
    _tree_lock: threading.Lock = field(default_factory=threading.Lock)
    untracked: frozenset[str] = frozenset()  # untracked files at the start: not in the snapshot

    @classmethod
    def snapshot(
        cls, workspace: Path, session_dir: Path, shell: ShellInfo, stop: Stop | None = None
    ) -> Baseline | None:
        """Record the code as it is now (tracked files, including uncommitted edits)."""
        top = _git(workspace, "rev-parse", "--show-toplevel", stop=stop)
        if top is None or top.returncode != 0:
            return None
        root = Path(top.stdout.decode("utf-8", "replace").strip())
        # a commit of the dirty tree; empty when clean
        stash = _git(root, "stash", "create", stop=stop)
        if stash is not None and stash.returncode != 0:
            # it refuses while only the files' times differ from the index (a fresh copy, a
            # container image); `git status` brings the index up to date
            _git(root, "status", "--porcelain", "-uno", stop=stop)
            stash = _git(root, "stash", "create", stop=stop)
        if stash is None or stash.returncode != 0:
            return None  # HEAD would silently drop edits present at the start: no check
        rev = stash.stdout.decode().strip()
        if not rev:
            head = _git(root, "rev-parse", "HEAD", stop=stop)
            if head is None or head.returncode != 0:
                return None
            rev = head.stdout.decode().strip()
        others = ("ls-files", "-z", "-o", "--exclude-standard", *without_heavy(root))
        listed = _git(root, *others, timeout=60, stop=stop)
        if listed is None or listed.returncode != 0:
            return None  # which files the snapshot lacks is unknown: no claim of absence
        untracked = frozenset(
            raw.decode("utf-8", "replace") for raw in listed.stdout.split(b"\0") if raw
        )
        return cls(
            root=root,
            workspace=workspace,
            rev=rev,
            session_dir=session_dir,
            shell=shell,
            untracked=untracked,
        )

    def drop_tree(self) -> None:
        """Free the disk space of the extracted code; a later use extracts it again."""
        with self._tree_lock:
            self._round += 1  # a thread still writing its copy removes it at its end
            tree, self.tree, self._extracting = self.tree, None, None
        if tree is not None:
            shutil.rmtree(tree, ignore_errors=True)

    def extract(self) -> asyncio.Future[Path | None]:
        """Start writing the snapshot, unless it is there or being written."""
        if self._extracting is None:
            work = asyncio.to_thread(self._extract, self._round)
            self._extracting = asyncio.ensure_future(work)
        return self._extracting

    async def _prepare(
        self, python: str, env: dict[str, str], deadline: float
    ) -> tuple[Path, list[str]] | None:
        """The extracted snapshot and the import paths into it."""
        tree = await asyncio.shield(self.extract())  # a cancel never races a second extract
        if tree is None:
            return None
        paths = await self._import_paths(python, env, tree, deadline)
        return None if paths is None else (tree, paths)

    async def _import_paths(
        self, python: str, env: dict[str, str], tree: Path, deadline: float
    ) -> list[str] | None:
        """PYTHONPATH for the snapshot: every place the interpreter imports project code from,
        moved into the snapshot, ahead of everything else."""
        if python not in self.import_dirs:
            script = self.session_dir / "baseline" / "import_paths.py"
            script.write_text(IMPORT_PATHS, encoding="utf-8")
            word = msys_to_windows(python) if os.name == "nt" else python
            path = env.get("PATH") or os.environ.get("PATH")
            text, code = await self._start(  # no shell: PowerShell would only print a quoted path
                [shutil.which(word, path=path) or word, str(script)],
                self.workspace,
                env,
                deadline,
            )
            if text is None or code != 0:
                return None
            dirs: list[str] = []
            for raw_line in text.splitlines():
                line = raw_line.strip()
                rel = _inside(Path(line), self.root) if line else None
                if rel is not None and rel.as_posix() not in dirs:
                    dirs.append(rel.as_posix())
            self.import_dirs[python] = dirs
        moved = [str(tree / d) for d in self.import_dirs[python]]
        for extra in (tree, tree / "src"):
            if str(extra) not in moved:
                moved.append(str(extra))
        return moved

    def _pythonpath(self, front: list[str], env: dict[str, str]) -> str:
        """``front`` (snapshot paths), then the user's entries that lie outside the
        repository (inside it they would import the changed code; ``_import_paths``
        already moved them into the snapshot)."""
        old = env.get("PYTHONPATH") or os.environ.get("PYTHONPATH") or ""
        kept = [e for e in old.split(os.pathsep) if e and _inside(Path(e), self.root) is None]
        return os.pathsep.join(front + kept)

    async def _start(
        self, argv: list[str], cwd: Path, env: dict[str, str], deadline: float, command: str = ""
    ) -> tuple[str | None, int | None]:
        budget = deadline - time.monotonic()
        if budget < 3:
            return None, None
        try:
            run = await ProcessRun.start(
                argv,
                cwd=cwd,
                env=shell_env(env),
                log_path=self.session_dir / "baseline" / f"run-{time.monotonic_ns()}.log",
                command=command or shlex.join(argv),
            )
        except OSError:
            return None, None
        try:
            finished = await run.wait(budget)
        except BaseException:
            await run.kill_on_cancel()
            raise
        if not finished:
            await run.kill()
            return None, None
        text, _ = run.output_text()
        return text, run.returncode

    def _extract(self, number: int = 0) -> Path | None:
        """The original code under the session directory: tracked files from the snapshot,
        plus ignored build products from the work tree (compiled extensions, generated
        version files) that a test run needs."""
        if self.tree is not None or self.broken:
            return self.tree
        # a directory of its own: one from before ``drop_tree`` may still be going
        tree = self.session_dir / "baseline" / (f"tree-{number}" if number else "tree")
        index = tree.with_name(f"index-{number}")
        try:
            if tree.exists():
                shutil.rmtree(tree)
            tree.mkdir(parents=True)
            # not `git archive`: it leaves out what .gitattributes marks export-ignore,
            # often the tests
            for args in (
                ["read-tree", self.rev],
                ["checkout-index", "-a", "-q", f"--prefix={tree.as_posix()}/"],
            ):
                done = subprocess.run(
                    ["git", *args],
                    cwd=self.root,
                    env={**os.environ, "GIT_INDEX_FILE": str(index)},
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=120,
                    check=False,
                )
                if done.returncode != 0:
                    raise OSError(f"git {args[0]} failed")
            self._copy_ignored(tree)
        except (OSError, subprocess.TimeoutExpired):
            self.broken = number == self._round
            with contextlib.suppress(OSError):
                shutil.rmtree(tree)
            return None
        finally:
            with contextlib.suppress(OSError):
                index.unlink()
        with self._tree_lock:
            if number == self._round:
                self.tree = tree
                return tree
        shutil.rmtree(tree, ignore_errors=True)
        return None

    def _copy_ignored(self, tree: Path) -> None:
        listed = _git(self.root, "ls-files", "-z", "-o", "-i", "--exclude-standard", timeout=60)
        if listed is None or listed.returncode != 0:
            return
        total = 0
        for raw in listed.stdout.split(b"\0"):
            if not raw:
                continue
            rel = raw.decode("utf-8", "replace")
            if SKIP_DIRS.intersection(rel.split("/")):
                continue
            src = self.root / rel
            try:
                size = src.stat().st_size
            except OSError:
                continue
            if not src.is_file() or size > MAX_FILE_BYTES or total + size > MAX_COPY_BYTES:
                continue
            dest = tree / rel
            with contextlib.suppress(OSError):
                if not dest.parent.resolve().is_relative_to(tree.resolve()):
                    continue  # through a link of the original tree, out of the copy
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.is_symlink():  # the copy would go to where it leads
                    dest.unlink()
                if dest.is_dir():  # a folder then, a file now: copy2 would write into it
                    continue
                shutil.copy2(src, dest)
                total += size
