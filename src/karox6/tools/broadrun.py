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
import os
import re
import shlex
import threading
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from karox6.tools.base import ToolContext

FILES = 3  # this many test files are a broad run too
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
# what may stand beside the tests: commands that change no file, whatever their arguments
_READERS = {"echo", "true", "pwd", "sleep", "ls", "cat", "head", "tail", "grep"}
_READERS |= {"wc", "diff", "comm", "cut", "tr"}
# `sed` scripts that print or substitute; `w` and `e` write files and run commands
_SED = re.compile(
    r"[\d,$]+[pdq]|/[^/]*/[pd]|s([/|#,])(?:\\.|(?!\1)[^\\\n])*\1(?:\\.|(?!\1)[^\\\n])*\1[gpI\d]*"
)
# variables other programs read: setting one changes what the tests run with
_KNOWN_VARIABLES = re.compile(r"(?:PY\w*|PATH|HOME|LANG|LC_\w+|TZ|TMPDIR|VIRTUAL_ENV|CI)=")
_QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
_REDIRECT = re.compile(r"(?:\d|&)?>[>|]?\s*([^\s;|&]*(?:&\d)?)")
_SUBSTITUTION = re.compile(r"\$\(([^()]*)\)")
_PYTHON = re.compile(r"(?:^|/)(?:python|pypy)[\d.]*(?:\.exe)?$", re.I)
_WRAPPERS = {"timeout", "time", "nice", "stdbuf", "exec"}
_RUNNERS = {"pytest", "py.test", "unittest", "tox", "nox"}
# words that may come before the runner: wrappers and their options
_BEFORE_A_RUNNER = {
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
# pytest options. Reports: final_check has its own. Flags and values are passed on.
_REPORT = {"--tb", "--durations", "--color", "--maxfail"}
_REPORT_FLAGS = {"--no-header", "--no-summary", "--verbose", "--quiet", "--exitfirst"}
_REPORT_FLAGS |= {"--showlocals", "--disable-warnings", "--continue-on-collection-errors"}
_FLAGS = {"--no-cov", "--forked", "--strict-markers", "--runslow", "--run-slow"}
_VALUES = {"-p", "-c", "-o", "-n", "-W", "-m", "--ignore", "--ignore-glob", "--deselect"}
_VALUES |= {"--timeout", "--import-mode", "--rootdir", "--confcutdir", "--dist"}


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
        python = found.python
        if "/" in python.split()[-1]:
            place = places[-1 if found.entered is None else found.entered]
            if not (place / python.split()[-1]).is_file():
                return None  # `source .venv/bin/activate` that failed, then another interpreter
            if place != cwd:
                python = (place / python).as_posix()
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
        args: dict[str, object] = {"related_tests": targets}
        if found.options:
            args["pytest_args"] = found.options
        if python != "python":
            args["python"] = python
        if cwd.resolve() != ctx.workspace.resolve():
            args["workdir"] = cwd.as_posix()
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


@dataclass(slots=True)
class Broad:
    key: str
    targets: list[str]
    listed: bool  # some targets come from a list the shell makes
    options: list[str]
    python: str
    moved: list[str]  # directories entered before the tests
    entered: int | None  # after how many of them ``python``'s environment was activated


def parse(command: str) -> Broad | None:
    """A command that runs pytest broadly, or compares with the original code (`git stash`,
    pytest, `git stash pop`), and otherwise only reads. None for every other command."""
    plain = _without_substitutions(command)
    if plain is None:
        return None
    runs: list[tuple[list[str], list[str], str]] = []
    moved: list[str] = []
    venv = ""
    entered = None
    stash = 0  # 1: stashed, 2: and restored
    depth = 0  # of subshells
    for piece, piped in _pieces(plain):
        bare = piece.strip()
        inner = bare.lstrip("( \t")
        depth += bare[: len(bare) - len(inner)].count("(")
        bare = inner.rstrip(") \t")
        words = _checked_words(bare)
        if words is None or (depth and words[:1] in (["cd"], ["source"], ["."])):
            return None  # what holds for a subshell only
        depth -= inner[len(bare) :].count(")")
        if not words:
            continue
        found = _segment(words)
        if found is not None:
            python = _python(words, venv)
            if found[0] not in ("pytest", "py.test") or python is None:
                return None
            if not any(w in _NOT_A_RUN for w in found[1]):
                read = _options(found[1])
                if read is None:
                    return None
                runs.append((*read, python))
        elif words[0] == "cd":
            if runs or len(words) != 2 or re.search(r"[$~]|^-$", words[1]):
                return None
            moved.append(words[1])
        elif words[0] in ("source", "."):
            match = re.fullmatch(r"(.+)/bin/activate", words[-1])
            if runs or len(words) != 2 or match is None or "$" in words[1]:
                return None
            venv, entered = match[1], len(moved)
        elif words[:2] == ["git", "stash"]:
            what = words[2] if len(words) > 2 and not words[2].startswith("-") else "push"
            if what in ("push", "save") and stash in (0, 2):
                stash = 1
            elif words[2:] in (["pop"], ["pop", "-q"], ["pop", "--quiet"]) and stash == 1:
                stash = 2
            elif what not in ("list", "show"):
                return None
        elif not _only_reads(words, piped):
            return None
    if not runs or stash == 1 or any(r[1:] != runs[0][1:] for r in runs):
        return None  # nothing to say, or runs that differ in more than their targets
    targets = list(dict.fromkeys(t for r in runs for t in r[0]))
    known = [t for t in targets if "$" not in t]
    if not stash and not any(_wide(r[0]) for r in runs):
        return None
    key = " ".join(["stash" if stash else "run", *sorted(targets), *runs[0][1]])
    python = runs[0][2]
    if not venv or not python.startswith(f"{venv}/"):
        entered = None
    return Broad(key, known, len(known) < len(targets), runs[0][1], python, moved, entered)


def cut(command: str) -> tuple[int, Broad] | None:
    """Where in ``command`` its first broad test run begins, or the `git stash` of a
    comparison, and that run. None when there is none, or when it cannot be told where a shell
    would be at that point."""
    places = ""  # the directories and the environment entered so far
    stash: tuple[int, str] | None = None
    for start, end, after in _statements(command):
        text = command[start:end].strip()
        words = text.split()
        if words[:1] == ["export"] or (words and re.fullmatch(r"\w+=\S*", " ".join(words))):
            if words[0] == "export" or _KNOWN_VARIABLES.match(text):
                return None  # final_check would run without it
        elif words[:1] in (["cd"], ["source"], ["."]):
            places += re.sub(r"\s*\d?>\s*(?:&\d|/dev/null)", "", text) + "; "
        elif words[:2] == ["git", "stash"]:
            what = words[2] if len(words) > 2 and not words[2].startswith("-") else "push"
            if stash is None and what in ("push", "save") and after != "||":
                stash = (start, places)
            elif what in ("pop", "apply"):
                stash = None
        else:
            run = _pieces(text)[0][0]
            if stash is not None:
                found = parse(f"{stash[1]}git stash; {run}; git stash pop")
                if found is not None:
                    return stash[0], found
            elif after != "||":
                found = parse(places + run)
                if found is not None:
                    return start, found
    return None


def _statements(command: str) -> list[tuple[int, int, str]]:
    """(start, end, the operator before) of the statements of ``command``, a pipeline being
    one, up to the first loop, condition or function: what those run is not known here."""
    out: list[tuple[int, int, str]] = []
    waiting: list[tuple[str, bool]] = []  # here-documents whose text begins on the next line
    start, before, quote, depth, i = 0, "", "", 0, 0
    size = len(command)
    while i <= size:
        char = command[i : i + 1]
        if quote:
            if char == "\\" and quote == '"':
                i += 1
            elif char == quote:
                quote = ""
            i += 1
            continue
        operator = ""
        if char == "\\":
            i += 2
            continue
        if char and char in "\"'`":
            quote = char
        elif char == "#" and (i == 0 or command[i - 1] in " \t\n;"):
            while i < size and command[i] != "\n":
                i += 1
            continue
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif command[i : i + 3] == "<<<":
            i += 3
            continue
        elif match := re.compile(r"<<(-?)\s*(['\"]?)([\w.-]+)\2").match(command, i):
            waiting.append((match[3], bool(match[1])))
            i = match.end()
            continue
        elif char == "\n" and waiting:
            for name, tabs in waiting:
                while i < size:
                    line_end = command.find("\n", i + 1)
                    line_end = size if line_end < 0 else line_end
                    line = command[i + 1 : line_end]
                    i = line_end
                    if (line.lstrip("\t") if tabs else line) == name:
                        break
            waiting = []
            operator = "\n"
        elif depth == 0:
            if command[i : i + 2] in ("&&", "||"):
                operator = command[i : i + 2]
            elif char in ("", ";", "\n"):
                operator = char or "end"
            elif char == "&" and command[i - 1 : i] != ">" and command[i : i + 2] != "&>":
                operator = char
        if operator:
            text = command[start:i]
            if re.match(
                r"\s*(?:(?:for|while|until|if|case|select|function)\b|\{|[\w-]+\s*\(\))", text
            ):
                return out
            if text.strip():
                out.append((start, i, before))
                before = operator
            i += len(operator) if operator in ("&&", "||") else 1
            start = i
            continue
        i += 1
    return [] if quote or depth else out


def _wide(targets: list[str]) -> bool:
    """The whole suite, a directory, a list, or several files; never a single test."""
    if any("::" in t for t in targets):
        return False
    files = [t for t in targets if t.endswith(".py")]
    return not targets or len(files) >= FILES or len(files) < len(targets)


def _checked_words(piece: str) -> list[str] | None:
    """The words of a simple command without its redirections. None when it cannot be read
    or writes a file outside /tmp."""
    outside = _QUOTED.sub("?", piece)  # which no redirection to /tmp may contain
    if re.search(r"[(){}`]|<", outside.replace("${", "").replace("}", "")):
        return None
    if re.search(r"\\\w", outside):
        return None  # a Windows path: what it means depends on the shell
    for target in _REDIRECT.findall(outside):
        if not re.fullmatch(r"&\d|/dev/null|/tmp/[\w./-]+", target) or ".." in target:
            return None
    try:
        words = shlex.split(piece)
    except ValueError:
        return None
    return _unredirected(words)


def _only_reads(words: list[str], piped: bool) -> bool:
    if _PYTHON.search(words[0]) and words[1:2] == ["-m"] and words[2:3] in (["mypy"], ["ruff"]):
        words = words[2:]
    head = words[0]
    if re.fullmatch(r"\w+=.*", head, re.S):  # T="..." for a later command, not its environment
        name = head.partition("=")[0]
        return len(words) == 1 and not _KNOWN_VARIABLES.match(head) and name not in os.environ
    if head == "git":
        safe = words[1:2] in (["diff"], ["status"], ["log"], ["show"])
        return safe and not any(w.startswith(("--output", "--ext-diff")) for w in words)
    if head == "ruff":
        return words[1:2] == ["check"] and not any(
            re.match(r"-o|--output|.*fix|--add-noqa", w) for w in words[2:]
        )
    if head == "mypy":
        return not any(re.match(r"--\S*(?:report|junit|install)", w) for w in words[1:])
    if head == "date":
        return all(w.startswith("+") for w in words[1:])
    if head == "uniq":  # its second file is written
        return all(w.startswith("-") for w in words[1:])
    if head == "sed":
        scripts = [w for w in words[1:] if not w.startswith("-")]
        plain = all(w in ("-n", "-E", "-r", "-nE") for w in words[1:] if w.startswith("-"))
        return plain and bool(scripts) and _SED.fullmatch(scripts[0]) is not None
    if head == "sort":
        return not any(w.startswith(("-o", "--output")) for w in words)
    if head in ("rm", "tee"):
        paths = [w for w in words[1:] if not w.startswith("-")]
        return (
            bool(paths)
            and all(re.fullmatch(r"/tmp/[\w.*/-]+", p) for p in paths)
            and (not any(".." in p for p in paths) and (head == "rm" or piped))
        )
    return head in _READERS


def _without_substitutions(command: str) -> str | None:
    """``command`` with `$_` for every `$( )`; None when one does more than read."""
    while (match := _SUBSTITUTION.search(command)) is not None:
        for piece, piped in _pieces(match[1]):
            words = _checked_words(piece)
            if words is None or (words and not _only_reads(words, piped)):
                return None
        command = f"{command[: match.start()]}$_{command[match.end() :]}"
    return None if "$(" in command else command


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
            char in "&|" and (command[i - 1 : i] == ">" or command[i : i + 2] == "&>")
        ):
            double = command[i + 1 : i + 2] == char and char in "|&"
            out.append((command[start:i], piped))
            piped = char == "|" and not double
            i += 1 + double
            start = i
            continue
        i += 1
    return [*out, (command[start:], piped)]


def _options(words: list[str]) -> tuple[list[str], list[str]] | None:
    """Targets and the options to pass on. None for an option that selects tests in a way
    final_check would lose, or that is not known here."""
    targets: list[str] = []
    kept: list[str] = []
    i = 0
    while i < len(words):
        word = words[i]
        name, eq, _ = word.partition("=")
        i += 1
        if not word.startswith("-"):
            targets.append(word.removeprefix("./").rstrip("/") or ".")
        elif name in _REPORT:
            i += not eq
        elif (
            name in _REPORT_FLAGS
            or re.fullmatch(r"-(?:[qvsxl]+|r\w+)", word)
            or (re.match(r"--junit-?xml=/tmp/[\w./-]+$", word) and ".." not in word)
        ):
            continue
        elif name in _FLAGS:
            kept.append(word)
        elif name in _VALUES or (not word.startswith("--") and word[:2] in _VALUES):
            pair = [word]
            if word in _VALUES:
                if i >= len(words):
                    return None
                pair.append(words[i])
                i += 1
            if "$" in pair[-1]:
                return None
            if pair != ["-p", "no:cacheprovider"]:
                kept += pair
        elif word == "-k" and re.fullmatch(
            r"not [\w-]+(?: and not [\w-]+)*", " ".join(words[i : i + 1])
        ):
            kept += [word, words[i]]  # leaves tests out; a choice of tests would hide the new one
            i += 1
        else:
            return None
    return list(dict.fromkeys(targets)), kept


def _python(words: list[str], venv: str) -> str | None:
    """How the command starts Python, as final_check wants it; None when that cannot be said
    (an environment variable for this command, a launcher final_check does not take)."""
    from karox6.tools.finalcheck import PYTHON_CMD

    i = 0
    while i < len(words):
        name = PurePosixPath(words[i].replace("\\", "/")).name.lower().removesuffix(".exe")
        if name in _WRAPPERS or words[i].startswith("-") or re.fullmatch(r"\d+[smh]?", words[i]):
            i += 1
            continue
        break
    start = words[i:]
    for k, word in enumerate(start):
        path = PurePosixPath(word.replace("\\", "/"))
        name = path.name.lower().removesuffix(".exe")
        if name not in ("pytest", "py.test"):
            continue
        lead = start[:k]
        if lead[-1:] == ["-m"]:
            lead = lead[:-1]
        elif len(path.parts) > 1:  # .venv/bin/pytest
            lead = [*lead, (path.parent / "python").as_posix()]
        else:
            lead = [*lead, "python"]
        if venv and lead in (["python"], ["python3"]):
            lead = [f"{venv}/bin/python"]
        elif venv and len(lead) == 1 and "/" not in lead[0]:
            return None  # python3.12: of the environment only if it is there
        text = " ".join(lead)
        return text if PYTHON_CMD.fullmatch(text) else None
    return None


def _changed_code(ctx: ToolContext) -> bool:
    """Has a file other than a test changed since the session started? Before that a broad
    run is a look at the project as it is."""
    from karox6.tools.finalcheck import changed_paths

    base = ctx.original
    if base is None or base.broken:
        return False
    return any(p.endswith(".py") and not _TEST_PATH.search(p) for p in changed_paths(base))


def _state(ctx: ToolContext) -> object:
    """What tells the Python files as they are now from the same files after an edit."""
    from karox6.tools.finalcheck import changed_paths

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
        if re.fullmatch(r"python[\d.]*|py", base) or base in _BEFORE_A_RUNNER:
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
