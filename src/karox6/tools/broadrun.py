"""KaroX's answer to a broad test run by shell when final_check is offered.

In recorded trials the model ran directories or the whole suite by shell, often two or three
times, and only then called final_check, which runs them again. Sentences in the system
prompt did not change that (bench data/prereg/fc1.md, replay 2); an answer at the moment of
the command did (replay 3). Each command is answered once: sent again, it runs.

A command that provably does nothing but read and run pytest is answered as a whole. One
that does more first (an edit, a narrow test, a script) runs up to the broad tests and is
answered there: in recorded trials half the time of long test runs was behind such commands.
Everything not understood here runs as it always did."""

from __future__ import annotations

import contextlib
import glob
import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from karox6.tools.broad_parse import READERS, Broad, cut, parse
from karox6.tools.broad_words import REPORT_FLAGS, VALUES

if TYPE_CHECKING:
    from karox6.tools.base import ToolContext

ANSWERS = 2  # until the next final check; a model that insists has its reasons
SHOWN = 160  # characters of the part that was not run
_WRITES = re.compile(r"<<|\bsed\s+-\w*i|\bgit\s+(?:commit|add|checkout|apply)\b")
_CLEANS = re.compile(
    r"\b(?:mv|cp|rm|ln|kill|pkill|docker|podman|systemctl|service|git\s+(?:restore|stash|reset))\b"
)
_NOTHING_RAN = "[not run, nothing of this command]"
_TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|testing)/|(?:^|/)(?:test_[^/]*|[^/]*_test|conftest)\.py$"
)
READERS |= {"wc", "diff", "comm", "cut", "tr"}
REPORT_FLAGS |= {"--showlocals", "--disable-warnings", "--continue-on-collection-errors"}
VALUES |= {"--timeout", "--import-mode", "--rootdir", "--confcutdir", "--dist"}


@dataclass(slots=True)
class BroadRuns:
    """One per session."""

    answered: set[str] = field(default_factory=set)
    insists: bool = False  # it sent a command again: it is left alone from then on
    checked: object = None  # the code final_check has seen: tests on that code just run
    lock: threading.Lock = field(default_factory=threading.Lock)  # calls may run side by side

    def answer(self, command: str, ctx: ToolContext, cwd: Path) -> str | None:
        """What to say instead of running ``command``, or None to run it."""
        found = parse(command)
        return None if found is None else self._say(found, ctx, cwd, _NOTHING_RAN)

    def stop(self, command: str, ctx: ToolContext, cwd: Path) -> tuple[str, str] | None:
        """For a command ``answer`` lets through: the part before its broad tests, which is
        to run, and what to say instead of running the rest."""
        found = cut(command)
        if found is None:
            return None
        at, broad = found
        if _WRITES.search(command, at):
            return None  # an edit would be lost with the tests
        if _CLEANS.search(command, at):
            return None  # what the first part set up would stay
        before = command[:at].rstrip().removesuffix("&&")
        rest = command[at:].strip()
        line = rest.splitlines()[0]
        line = line if len(line) <= SHOWN and line == rest else line[:SHOWN] + " ..."
        said = self._say(broad, ctx, cwd, f"[stopped here; not run: `{line}`]")
        return None if said is None else (before, said)

    def _say(self, found: Broad, ctx: ToolContext, cwd: Path, ran: str) -> str | None:
        places = [cwd]
        for step in found.moved:
            cwd = Path(ctx.resolve(step)) if step.startswith("/") else cwd / step
            places.append(cwd)
        if self.insists or not cwd.is_dir() or not _changed_code(ctx):
            return None
        if self.checked is not None and self.checked == _state(ctx):
            return None
        args = _check_args(found, places, ctx)
        if args is None:
            return None
        if not self._first(found.key):
            return None
        listed = " (add the test files your command would have listed)" if found.listed else ""
        return (
            f"{ran} Broad test runs and comparisons with the original code belong to the final "
            "check. If the change and its test are written, call final_check with your new tests "
            f"and {json.dumps(args)}{listed}: it runs them once, "
            "together with your new tests, and compares failures with the original code. If you "
            "are still working, run only the test file nearest to the change. To run "
            f"{'this command' if ran == _NOTHING_RAN else 'that part'} anyway, send it again."
        )

    def seen(self, ctx: ToolContext) -> None:
        """final_check begins: the next change of the code may be answered again."""
        with self.lock:
            self.checked = _state(ctx)
            self.answered.clear()

    def _first(self, key: str) -> bool:
        with self.lock:
            self.insists = self.insists or key in self.answered
            if self.insists or len(self.answered) >= ANSWERS:
                return False
            self.answered.add(key)
            return True


def _check_args(found: Broad, places: list[Path], ctx: ToolContext) -> dict[str, object] | None:
    cwd = places[-1]
    python = found.python
    if "/" in python.split()[-1]:
        place = places[-1 if found.entered is None else found.entered]
        if not (place / python.split()[-1]).is_file():
            return None  # `source .venv/bin/activate` that failed, then another interpreter
        if place != cwd:
            python = (place / python).as_posix()
    targets = _targets(found, cwd)
    if targets is None:
        return None
    args: dict[str, object] = {"related_tests": targets}
    if found.options:
        args["pytest_args"] = found.options
    if python != "python":
        args["python"] = python
    if cwd.resolve() != ctx.workspace.resolve():
        args["workdir"] = cwd.as_posix()
    return args


def _targets(found: Broad, cwd: Path) -> list[str] | None:
    targets: list[str] = []
    for target in found.targets:
        many = re.search(r"[*?\[]", target) and "::" not in target
        names = sorted(glob.glob(target, root_dir=cwd)) if many else [target]
        there = many or (cwd / target.partition("::")[0]).exists()
        if not names or len(names) > 100 or "**" in target or not there:
            return None
        targets += [n.replace("\\", "/") for n in names]
    if not targets and not found.listed:
        targets = [d for d in ("tests", "test") if (cwd / d).is_dir()] or ["."]
    return targets


def _changed_code(ctx: ToolContext) -> bool:
    """Has a file other than a test changed since the session started? Before that a broad
    run is a look at the project as it is."""
    from karox6.tools.finalcheck.changed import changed_paths

    base = ctx.original
    if base is None or base.broken:
        return False
    return any(p.endswith(".py") and not _TEST_PATH.search(p) for p in changed_paths(base))


def _state(ctx: ToolContext) -> object:
    """What tells the Python files as they are now from the same files after an edit."""
    from karox6.tools.finalcheck.changed import changed_paths

    base = ctx.original
    out: list[tuple[str, int, int]] = []
    if base is None:
        return out
    for name in changed_paths(base):
        if name.endswith(".py"):
            with contextlib.suppress(OSError):
                about = (base.root / name).stat()
                out.append((name, about.st_mtime_ns, about.st_size))
    return sorted(out)
