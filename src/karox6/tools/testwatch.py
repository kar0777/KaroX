"""Test watch: which test a silent pytest run is in.

A test run piped to ``tail`` shows nothing until it ends; when one test hangs (a network test
without network) the model waits out its whole wait limit, 400-600 s in the bench, without
knowing the run is stuck. With the watch on, KaroX loads a tiny pytest plugin into its pytest
commands (``PYTEST_PLUGINS``, its directory appended to ``PYTHONPATH``) that appends one line
per test start and finish to a file in the session directory. A silent run's status then names
how many tests finished, which failed, and which test it is in and for how long; a wait on a
background job comes back early, once per test, when a single test has run for HANG_S.

Only where loading the plugin cannot break the run: never when the command sets PYTHONPATH or
PYTEST_PLUGINS itself, runs python in isolated mode, or hands the run to another environment
(tox, nox, docker, ssh, sudo). If the plugin still fails to load, KaroX says the error is its
own and turns the watch off for the session."""

from __future__ import annotations

import os
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

MODULE = "karox_pytest_watch"  # + a per-session suffix: no clash with a user's module
HANG_S = 90.0
POLL_S = 5.0  # how often a wait looks at the watch file
PYTEST = re.compile(r"\b(py\.test|pytest)\b")
UNSAFE = re.compile(
    r"PYTHONPATH|PYTEST_PLUGINS|python[\w.]*\s+-[A-Za-z]*[IE]\b|\benv\s+-i\b"
    r"|\b(?:tox|nox|docker|podman|ssh|sudo)\b"
)
LOAD_ERROR = re.compile(rf"Error importing plugin \"?{MODULE}|No module named '?{MODULE}")
# Only the first pytest process writes: a pytest a test starts (subprocess) and xdist workers
# inherit the environment but stay silent (xdist's controller sees its workers' tests).
PLUGIN = '''"""Loaded into pytest by KaroX: a line per test start/finish to $KAROX_PYTEST_WATCH."""
import os
import time

_PATH = None
if os.environ.get("KAROX_PYTEST_WATCH") and not os.environ.get("KAROX_PYTEST_WATCH_OWNER"):
    _PATH = os.environ["KAROX_PYTEST_WATCH"]
    os.environ["KAROX_PYTEST_WATCH_OWNER"] = str(os.getpid())


def _write(line):
    if _PATH:
        try:
            with open(_PATH, "a", encoding="utf-8") as fh:
                fh.write(line + "\\n")
        except OSError:
            pass


def pytest_runtest_logstart(nodeid, location):
    _write("S %.1f %s" % (time.time(), nodeid))


def pytest_runtest_logreport(report):
    if report.failed:
        _write("X %.1f %s" % (time.time(), report.nodeid))


def pytest_runtest_logfinish(nodeid, location):
    _write("F %.1f %s" % (time.time(), nodeid))
'''


@dataclass(slots=True)
class Progress:
    finished: int
    failed: list[str]
    running: str | None  # the test that has run longest, if any
    running_s: float
    open: dict[str, float] = field(default_factory=dict)  # running test -> start time


def read_progress(path: Path, now: float | None = None) -> Progress | None:
    """What the watch file says so far, or None when it has no line."""
    try:
        text = path.read_text("utf-8", "replace")
    except OSError:
        return None
    open_: dict[str, float] = {}
    finished = 0
    failed: dict[str, None] = {}
    for line in text.splitlines():
        parts = line.split(" ", 2)
        if len(parts) != 3:
            continue
        kind, at, node = parts
        try:
            stamp = float(at)
        except ValueError:
            continue
        if kind == "S":
            open_[node] = stamp
        elif kind == "F":
            if open_.pop(node, None) is not None:
                finished += 1
        elif kind == "X":
            failed[node] = None
    if not open_ and not finished:
        return None
    now = time.time() if now is None else now
    running = min(open_, key=lambda n: open_[n]) if open_ else None
    running_s = now - open_[running] if running else 0.0
    return Progress(finished, list(failed), running, running_s, open_)


def describe(progress: Progress) -> str:
    """One sentence for the model."""
    text = f" pytest so far: {progress.finished} tests finished"
    if progress.failed:
        shown = ", ".join(progress.failed[:5])
        more = f" (+{len(progress.failed) - 5} more)" if len(progress.failed) > 5 else ""
        text += f", {len(progress.failed)} failed ({shown}{more})"
    if progress.running:
        text += f"; now in {progress.running} for {int(progress.running_s)} s"
    return text + "."


def hang_note(progress: Progress) -> str:
    """Why KaroX stopped waiting: the hung test, what the run did before it, the choices."""
    return (
        f"\n[KaroX stopped waiting early: one test has run for {int(progress.running_s)} s."
        f"{describe(progress)} The command keeps running as a background job: wait again "
        "to let it finish, or job_kill it and rerun without that test (--deselect <id>); "
        "tests like it may hang too (-k can skip them by name).]"
    )


async def watch_wait(
    wait: Callable[[float], Awaitable[bool]],
    path: Path | None,
    reported: set[tuple[str, float]],
    limit_s: float,
    poll_s: float,
) -> tuple[bool, Progress | None]:
    """``wait(limit_s)`` in slices, stopping early when a test of the run has hung:
    (finished, the hang's progress or None)."""
    if path is None:
        return await wait(limit_s), None
    end = time.monotonic() + limit_s
    while (left := end - time.monotonic()) > 0:
        if await wait(min(left, poll_s)):
            return True, None
        if (progress := PytestWatch.stuck(path, reported)) is not None:
            return False, progress
    return False, None


@dataclass(slots=True)
class PytestWatch:
    directory: Path  # holds the plugin module
    module: str
    off: bool = False

    @classmethod
    def create(cls, session_dir: Path) -> PytestWatch | None:
        directory = session_dir / "testwatch"
        module = f"{MODULE}_{os.getpid()}_{time.monotonic_ns() % 10**9}"
        if os.pathsep in str(directory):  # a list separator in the path would split it
            return None
        try:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / f"{module}.py").write_text(PLUGIN, encoding="utf-8")
        except OSError:
            return None
        return cls(directory, module)

    def env(self, command: str, env: dict[str, str]) -> tuple[dict[str, str], Path] | None:
        """Environment that loads the plugin into this command's pytest, and the file it
        writes; None where that could change or break the run."""
        if self.off or not PYTEST.search(command) or UNSAFE.search(command):
            return None
        merged = {**os.environ, **env}
        if merged.get("PYTEST_PLUGINS"):
            return None
        path = self.directory / f"watch-{time.monotonic_ns()}.log"
        old = merged.get("PYTHONPATH", "")
        pythonpath = os.pathsep.join([p for p in (old, str(self.directory)) if p])
        return {
            "PYTEST_PLUGINS": self.module,
            "PYTHONPATH": pythonpath,
            "KAROX_PYTEST_WATCH": str(path),
        }, path

    def load_failed(self, output: str) -> str:
        """A note when the plugin could not load (the watch is then off for the session)."""
        if self.off or not LOAD_ERROR.search(output):
            return ""
        self.off = True
        return (
            f"[KaroX: the error about {MODULE} above is KaroX's own: it could not load its "
            "pytest watcher in this environment. The watcher is now off; rerun the command.]"
        )

    @staticmethod
    def stuck(path: Path, reported: set[tuple[str, float]]) -> Progress | None:
        """The run's progress when a test has run for HANG_S and no wait of this job came
        back for that run of it yet; ``running`` is then that test (it is remembered)."""
        progress = read_progress(path)
        if progress is None:
            return None
        now = time.time()
        hung = [
            (start, node)
            for node, start in progress.open.items()
            if now - start >= HANG_S and (node, start) not in reported
        ]
        if not hung:
            return None
        start, node = min(hung)
        reported.add((node, start))
        progress.running, progress.running_s = node, now - start
        return progress

    def cleanup(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)
