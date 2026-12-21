"""Test clock: how long this project's test commands take, measured by KaroX itself.

The model cannot see time. On Haiku the gap to Claude Code was a few whole-suite runs that
took 10-20 minutes where one test file would do (bench gap_analysis_1221). KaroX times every
finished test command, keeps the times per project between sessions, and says so:

* after a slow broad run: how long it took and that each repeat costs as much;
* when a known command goes to the background: how long it took last time;
* after a run that repeats a slow command: how much time its repeats cost in this session.

Facts and their cost only; the model decides what to run.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shlex
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path

from karox6.tools.atomic import write_atomic

SLOW_S = 120.0  # a run this long is worth a word
KEEP = 5  # durations kept per command signature
MAX_SIGNATURES = 200  # per project file

_SPLIT = re.compile(r"&&|\|\||;|\n")
_RUNNERS = {"pytest", "py.test", "unittest", "tox", "nox"}
# words that may come before the runner: env assignments, wrappers and their options
_WRAPPERS = {
    "timeout",
    "uv",
    "run",
    "poetry",
    "pdm",
    "hatch",
    "pipenv",
    "exec",
    "time",
    "env",
    "nice",
    "xvfb-run",
    "coverage",
    "-m",
    "--",
    "stdbuf",
    "-oL",
    "-eL",
}
_NOT_A_RUN = {
    "--version",
    "-V",
    "--help",
    "-h",
    "--collect-only",
    "--co",
    "--fixtures",
    "--markers",
    "--setup-plan",
}
# per runner: options that take the next word as their value (value not a target), and
# options whose value selects tests (kept in the signature)
_VALUE_OPTS = {
    "pytest": {
        "-p",
        "-c",
        "-o",
        "-n",
        "-W",
        "--rootdir",
        "--tb",
        "--maxfail",
        "--junitxml",
        "--junit-xml",
        "--timeout",
        "--durations",
        "--ignore",
        "--ignore-glob",
        "--deselect",
        "--basetemp",
        "--log-level",
        "--import-mode",
        "--confcutdir",
        "--dist",
        "-r",
        "--cov-report",
        "--cov-config",
        "--color",
        "--capture",
    },
    "unittest": {"-t", "--top-level-directory"},
    "tox": {"-c", "--workdir", "-p", "--parallel"},
    "nox": {"-f", "--noxfile"},
}
_SCOPE_OPTS = {
    "pytest": {"-k", "-m"},
    "unittest": {"-s", "--start-directory", "-p", "--pattern", "-k"},
    "tox": {"-e"},
    "nox": {"-s", "--session", "-k", "-t"},
}
_SCOPE_FLAGS = {"--lf", "--last-failed", "--ff", "--failed-first", "--sw", "--stepwise"}


def _words(text: str) -> list[str]:
    text = text.replace("\\", "/")  # Windows paths; shlex would eat the backslashes
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _unredirected(words: list[str]) -> list[str]:
    """``words`` without shell redirections (`2>&1`, `> out`, `&>out`)."""
    kept: list[str] = []
    target = False
    for word in words:
        if target:
            target = False
            continue
        match = re.match(r"^(?:\d|&)?>>?(&\d)?(.*)$", word)
        if match is None:
            kept.append(word)
        elif not match.group(1) and not match.group(2):
            target = True  # `>` alone: the file follows
    return kept


def _runner(word: str) -> str | None:
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
    return name if name in _RUNNERS else None


def _segment(words: list[str]) -> tuple[str, list[str]] | None:
    """(runner, its arguments) when the command words run tests, else None."""
    i = 0
    while i < len(words):
        word = words[i]
        name = _runner(word)
        if name is not None:
            return name, words[i + 1 :]
        base = word.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
        if re.fullmatch(r"python[\d.]*|py", base) or base in _WRAPPERS:
            i += 1
            continue
        if "=" in word and not word.startswith("-"):  # VAR=value
            i += 1
            continue
        if re.fullmatch(r"\d+[smh]?", word) or word.startswith("-"):  # timeout 900, -k 9
            i += 1
            continue
        return None
    return None


def signature(command: str, where: str = "") -> str | None:
    """A stable name for the test runs in ``command``: runner, targets (files,
    directories, node ids) and selecting options (-k, -m, -e, --lf); output filters and
    other options dropped. ``where`` (the directory relative to the workspace) is part of
    it. None when the command runs no tests."""
    parts: list[str] = []
    for segment in _SPLIT.split(command):
        for piece in segment.split("|"):  # `yes | pytest`: any stage of a pipeline
            found = _segment(_unredirected(_words(piece)))
            if found is None:
                continue
            runner, args = found
            if any(a in _NOT_A_RUN for a in args):
                break
            values, scopes = _VALUE_OPTS.get(runner, set()), _SCOPE_OPTS.get(runner, set())
            targets: list[str] = []
            skip: str | None = None
            for word in args:
                if skip is not None:
                    if skip:
                        targets.append(f"{skip} {word}")
                    skip = None
                    continue
                opt, eq, value = word.partition("=")
                if word in scopes:
                    skip = word
                elif eq and opt in scopes:
                    targets.append(f"{opt} {value}")
                elif len(word) > 2 and word[:2] in scopes and not word.startswith("--"):
                    targets.append(f"{word[:2]} {word[2:]}")
                elif word in _SCOPE_FLAGS:
                    targets.append(word)
                elif word.startswith("-"):
                    if word in values:
                        skip = ""
                elif runner == "unittest" and word == "discover":
                    continue
                else:
                    targets.append(word.removeprefix("./").rstrip("/") or ".")
            scope = " ".join(sorted(targets)) if targets else "<all>"
            parts.append(f"{runner} {scope}")
            break
    if not parts:
        return None
    sig = " ; ".join(parts)
    return f"{sig} @{where}" if where and where != "." else sig


def broad(sig: str) -> bool:
    """Whole suite, directories or markers: no single file, node id, -k or --lf selection."""
    for part in sig.split(" @", 1)[0].split(" ; "):
        runner, _, scope = part.partition(" ")
        if scope == "<all>":
            return True
        targets = scope.split(" ")
        if any(
            t.startswith("-k") or t in _SCOPE_FLAGS or "::" in t or t.endswith(".py")
            for t in targets
        ):
            continue
        if runner == "unittest" and any(
            "." in t and "/" not in t and t not in {".", ".."} for t in targets
        ):
            continue  # module ids
        return True
    return False


def human(seconds: float) -> str:
    seconds = round(seconds)
    if seconds < 60:
        return f"{seconds} s"
    minutes, rest = divmod(seconds, 60)
    return f"{minutes} min {rest:02d} s" if minutes < 10 else f"{minutes} min"


@dataclass
class TestClock:
    """Durations of test commands per signature: this session's and earlier sessions'
    (from ``path``, one JSON file per project)."""

    __test__ = False  # not a pytest class

    path: Path | None
    workspace: Path | None = None
    known: dict[str, list[float]] = field(default_factory=dict)  # all sessions, oldest first
    session: dict[str, list[float]] = field(default_factory=dict)  # this session

    @classmethod
    def create(cls, home: Path, workspace: Path) -> TestClock:
        root = workspace.resolve()
        key = hashlib.sha256(str(root).encode()).hexdigest()[:16]
        clock = cls(home / "testclock" / f"{key}.json", root)
        clock.known = clock._load()
        return clock

    def _load(self) -> dict[str, list[float]]:
        if self.path is None:
            return {}
        with contextlib.suppress(OSError, ValueError, TypeError, AttributeError):
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return {
                str(k): [float(x) for x in v][-KEEP:]
                for k, v in data.get("runs", {}).items()
                if isinstance(v, list)
            }
        return {}

    def where(self, cwd: Path | None) -> str:
        """``cwd`` relative to the workspace ("" for the workspace itself or outside it)."""
        if cwd is None or self.workspace is None:
            return ""
        try:
            rel = cwd.resolve().relative_to(self.workspace)
        except (ValueError, OSError):
            return ""
        return "" if str(rel) == "." else rel.as_posix()

    def last(self, sig: str) -> float | None:
        """The typical time of ``sig``: the median of its recent runs."""
        runs = self.known.get(sig)
        return statistics.median(runs) if runs else None

    def record(self, sig: str, seconds: float) -> None:
        self.session.setdefault(sig, []).append(seconds)
        merged = [*self.known.pop(sig, []), seconds][-KEEP:]
        self.known[sig] = merged  # re-inserted: the newest key last (evicted last)
        self._save(sig, seconds)

    def _save(self, sig: str, seconds: float) -> None:
        """Merge into the file as it is now (another session may have written to it)."""
        if self.path is None:
            return
        disk = self._load()
        disk[sig] = [*disk.pop(sig, []), seconds][-KEEP:]
        runs = dict(list(disk.items())[-MAX_SIGNATURES:])
        payload = json.dumps({"runs": runs, "saved": time.time()}).encode("utf-8")
        with contextlib.suppress(OSError):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(self.path, payload)

    def finished_note(self, command: str, seconds: float, cwd: Path | None = None) -> str:
        """Record a finished command and say what its time means, or ""."""
        sig = signature(command, self.where(cwd))
        if sig is None:
            return ""
        before = list(self.session.get(sig, []))
        self.record(sig, seconds)
        if seconds < SLOW_S:
            return ""
        if any(b >= SLOW_S for b in before):
            total = sum(before) + seconds
            return (
                f"\n[KaroX test clock: this test command took {human(seconds)}; "
                f"its {len(before) + 1} runs in this session took {human(total)} in all.]"
            )
        if broad(sig):
            return (
                f"\n[KaroX test clock: this test run took {human(seconds)}, and each repeat "
                "costs about as much. The test files of the code you change are quicker "
                "checks between edits.]"
            )
        return f"\n[KaroX test clock: this test command took {human(seconds)}.]"

    def background_note(self, command: str, running_s: float, cwd: Path | None = None) -> str:
        """For a command that went on running in the background: how long it usually
        takes, when that is known."""
        sig = signature(command, self.where(cwd))
        last = self.last(sig) if sig else None
        if last is None or last < SLOW_S / 2:
            return ""
        left = last - running_s
        if left > 5:
            return (
                f"\n[KaroX test clock: this test command took {human(last)} before, so "
                f"about {human(left)} more.]"
            )
        return f"\n[KaroX test clock: this test command took {human(last)} before.]"

    def running_hint(self, command: str, cwd: Path | None = None) -> str:
        """A short clause for a running job's status line, or ""."""
        sig = signature(command, self.where(cwd))
        last = self.last(sig) if sig else None
        if last is None or last < SLOW_S / 2:
            return ""
        return f"; it took {human(last)} before"
