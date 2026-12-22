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

from karox6.tools.testclock import _NOT_A_RUN, _VALUE_OPTS, _segment, _unredirected, _words

if TYPE_CHECKING:
    from karox6.tools.base import ToolContext

FILES = 3  # this many test files are a broad run too
ANSWERS = 2  # per session; a model that insists has its reasons
_TEST_PATH = re.compile(
    r"(?:^|/)(?:tests?|testing)/|(?:^|/)(?:test_[^/]*|[^/]*_test|conftest)\.py$"
)
# what may stand beside the tests: commands that change no file of the project
_READERS = {"echo", "true", "export", "set", "date", "pwd", "source", ".", "sleep", "mypy"}
_READERS |= {"ls", "cat", "head", "tail", "grep", "rg", "wc", "sort", "uniq", "diff", "comm", "cut"}
_FILTERS = {"tee", "awk", "tr", "xargs"}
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
            "[not run, nothing of this command] Broad test runs and comparisons with the original "
            "code belong to the final check. If the change and its test are written, call "
            f"final_check with your new tests and {json.dumps(args)}: it runs them once, together "
            "with your new tests, and compares failures with the original code. If you are still "
            "working, run only the test file nearest to the change. To run this command anyway, "
            "send it again."
        )


def parse(command: str) -> tuple[str, dict[str, object], list[str]] | None:
    """(signature, final_check arguments, directories entered) of a command that runs tests
    broadly, or compares them with the original code (`git stash`), and otherwise only reads.
    None for every other command: what changes files must run."""
    plain = _without_substitutions(command)
    if plain is None or "<<" in plain:
        return None
    runs: list[tuple[list[str], list[str]]] = []
    moved: list[str] = []
    stash = False
    for piece, piped in _pieces(plain):
        words = _unredirected(_words(piece.strip().strip("(){} \t")))
        if not words:
            continue
        found = _segment(words)
        if found is not None:
            if found[0] not in ("pytest", "py.test"):
                return None
            if "-V" not in found[1] and not any(w in _NOT_A_RUN for w in found[1]):
                runs.append((words, found[1]))
        elif words[0] == "cd" and len(words) == 2:
            if not runs:
                moved.append(words[1])
        elif words[0] == "git" and words[1:2] == ["stash"]:
            stash = True
        elif not _only_reads(words, piped):
            return None
    if not runs:
        return None
    targets: list[str] = []
    markers: list[str] = []
    wide = False
    for _, options in runs:
        found_targets, marker = _targets(options)
        targets += found_targets
        markers = markers or marker
        named = [t for t in found_targets if "::" in t]
        files = {t for t in found_targets if t.endswith(".py")}
        chosen = any(w.startswith("-k") for w in options) or bool(named)
        wide = wide or (not chosen and (len(files) >= FILES or len(files) < len(found_targets)))
        wide = wide or (not chosen and not found_targets)
    if not wide and not stash:
        return None
    known = [t for t in dict.fromkeys(targets) if "$" not in t]
    args: dict[str, object] = {"related_tests": known}
    if len(known) < len(set(targets)):
        args = {"related_tests": [*known, "..."]}  # a list the shell would have made
    if markers:
        args["pytest_args"] = markers
    python = _python(runs[0][0])
    if python:
        args["python"] = python
    return " ".join(["stash" if stash else "run", *sorted(set(targets))]), args, moved


def _only_reads(words: list[str], piped: bool) -> bool:
    head = PurePosixPath(words[0]).name
    if _PYTHON.search(words[0]) and words[1:2] == ["-m"]:
        words = words[2:]
        head = words[0] if words else ""
    if "=" in words[0] and not words[0].startswith("-"):  # T="..." for a later command
        return len(words) == 1
    if head == "git":
        return words[1:2] in (["diff"], ["status"], ["log"], ["show"])
    if head == "ruff":
        return words[1:2] == ["check"] and "--fix" not in words
    if head == "sed":
        return not any(w.startswith(("-i", "--in-place")) for w in words)
    if head == "rm":
        paths = [w for w in words[1:] if not w.startswith("-")]
        return bool(paths) and all(w.startswith("/tmp/") and ".." not in w for w in paths)
    return head in _READERS or (piped and head in _FILTERS)


def _without_substitutions(command: str) -> str | None:
    """``command`` with `$_` for every `$( )`; None when one of them does more than read."""
    while (start := command.find("$(")) >= 0:
        depth, end = 0, start + 1
        while end < len(command):
            depth += {"(": 1, ")": -1}.get(command[end], 0)
            if depth == 0:
                break
            end += 1
        inner = _without_substitutions(command[start + 2 : end])
        if depth or inner is None:
            return None
        for piece, piped in _pieces(inner):
            words = _unredirected(_words(piece))
            if words and not _only_reads(words, piped):
                return None
        command = f"{command[:start]}$_{command[end + 1 :]}"
    return None if "`" in command else command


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
