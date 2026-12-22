"""KaroX's answer to a broad test run by shell when final_check is offered.

In recorded trials the model ran directories or the whole suite by shell, often two or three
times, and only then called final_check, which runs them again. Sentences in the system
prompt did not change that (bench data/prereg/fc1.md, replay 2); an answer at the moment of
the command did (replay 3). Each command is answered once: sent again, it runs."""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from karox6.tools.testclock import _segment, _unredirected, _words, broad, signature

if TYPE_CHECKING:
    from karox6.tools.base import ToolContext

FILES = 3  # this many test files are a broad run too
ANSWERS = 2  # per session; a model that insists has its reasons
_TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|testing)/|(?:^|/)(?:test_[^/]*|[^/]*_test|conftest)\.py$"
)
# what may stand beside the test run in a command that does nothing else
_HARMLESS = {"cd", "echo", "true", "export", "set", "date", "pwd"}
_FILTERS = {"tail", "head", "grep", "tee", "cat", "sort", "uniq", "wc", "sed", "cut"}
_PYTHON = re.compile(r"(?:^|/)(?:python|pypy)[\d.]*(?:\.exe)?$", re.I)
_LAUNCHERS = {"uv", "poetry", "pdm", "hatch", "pipenv"}


@dataclass(slots=True)
class BroadRuns:
    """One per session."""

    answered: set[str] = field(default_factory=set)
    done: bool = False  # final_check has run: the model knows the way

    def answer(self, command: str, ctx: ToolContext, cwd: Path) -> str | None:
        """What to say instead of running ``command``, or None to run it."""
        if self.done or len(self.answered) >= ANSWERS:
            return None
        found = parse(command)
        if found is None:
            return None
        sig, args, moved = found
        if sig in self.answered or not _changed_code(ctx):
            return None
        for step in moved:
            cwd = Path(ctx.resolve(step)) if step.startswith(("/", "~")) else cwd / step
        if cwd.resolve() != ctx.workspace.resolve():
            args["workdir"] = cwd.as_posix()
        if not args["related_tests"]:
            args["related_tests"] = [d for d in ("tests", "test") if (cwd / d).is_dir()] or ["."]
        self.answered.add(sig)
        return (
            "[not run] A broad test run belongs to the final check. If the change and its test "
            f"are written, call final_check with your new tests and {json.dumps(args)}: it runs "
            "them once, together with your new tests, and compares failures with the original "
            "code. If you are still working, run only the test file nearest to the change. To "
            "run this command anyway, send it again."
        )


def parse(command: str) -> tuple[str, dict[str, object], list[str]] | None:
    """(signature, final_check arguments, directories entered) of a command that is one
    broad pytest run and nothing else; None for every other command."""
    if "<<" in command or "$(" in command or "`" in command:
        return None
    runs: list[tuple[list[str], list[str]]] = []
    moved: list[str] = []
    for piece, piped in _pieces(command):
        words = _unredirected(_words(piece))
        if not words:
            continue
        found = _segment(words)
        if found is not None:
            if found[0] not in ("pytest", "py.test"):
                return None
            runs.append((words, found[1]))
        elif piped and words[0] in _FILTERS:
            continue
        elif words[0] == "cd" and len(words) == 2 and not runs:
            moved.append(words[1])
        elif words[0] not in _HARMLESS:
            return None
    sig = signature(command)
    if len(runs) != 1 or sig is None:
        return None
    words, options = runs[0]
    targets, markers = _targets(options)
    if any("::" in t for t in targets) or any(w.startswith("-k") for w in options):
        return None
    if not broad(sig) and len({t for t in targets if t.endswith(".py")}) < FILES:
        return None
    args: dict[str, object] = {"related_tests": targets}
    if markers:
        args["pytest_args"] = markers
    python = _python(words)
    if python:
        args["python"] = python
    return sig, args, moved


def _pieces(command: str) -> list[tuple[str, bool]]:
    """The simple commands of ``command`` and whether each reads a pipe. Operators inside
    quotes are text."""
    out: list[tuple[str, bool]] = []
    start, piped, quote, i = 0, False, "", 0
    while i < len(command):
        char = command[i]
        if char == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char in ";|&\n" and not (
            char == "&" and (command[i - 1 : i] == ">" or command[i + 1 : i + 2] == ">")
        ):
            double = command[i + 1 : i + 2] == char and char in "|&"
            out.append((command[start:i], piped))
            piped = char == "|" and not double
            i += 1 + double
            start = i
            continue
        i += 1
    return [*out, (command[start:], piped)]


def _targets(options: list[str]) -> tuple[list[str], list[str]]:
    """The files and directories of a pytest command line, and its marker selection."""
    from karox6.tools.testclock import _VALUE_OPTS

    targets: list[str] = []
    markers: list[str] = []
    skip = ""
    for word in options:
        if skip:
            if skip == "-m":
                markers = ["-m", word]
            skip = ""
        elif word == "-m" or word in _VALUE_OPTS["pytest"]:
            skip = word
        elif not word.startswith("-"):
            targets.append(word.removeprefix("./").rstrip("/") or ".")
    return list(dict.fromkeys(targets)), markers


def _python(words: list[str]) -> str:
    """How the command starts Python, when that is not the plain `python`."""
    launcher = ""
    for i, word in enumerate(words):
        name = PurePosixPath(word).name
        if _PYTHON.search(word):
            full = f"{launcher} {word}".strip()
            return "" if full == "python" else full
        if name in _LAUNCHERS and words[i + 1 : i + 2] == ["run"]:
            launcher = f"{shlex.quote(word)} run"
        if name in ("pytest", "py.test"):
            break
    return f"{launcher} python" if launcher else ""


def _changed_code(ctx: ToolContext) -> bool:
    """Has a file other than a test changed since the session started? Before that a broad
    run is a look at the project as it is."""
    from karox6.tools.finalcheck import changed_paths

    base = ctx.original
    if base is None or base.broken:
        return False
    return any(p.endswith(".py") and not _TEST_PATH.search(p) for p in changed_paths(base))
