"""Whether a shell command runs a whole test suite, and which one."""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field

from karox6.tools.broad_words import (
    pieces,
    pytest_options,
    python_of,
    segment,
    statements,
    unredirected,
)

FILES = 3  # this many test files are a broad run too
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
# what may stand beside the tests: commands that change no file, whatever their arguments
READERS = {
    "echo",
    "true",
    "pwd",
    "sleep",
    "ls",
    "cat",
    "head",
    "tail",
    "grep",
    "wc",
    "diff",
    "comm",
    "cut",
    "tr",
}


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
    plan = _TestPlan()
    depth = 0  # of subshells
    for piece, piped in pieces(plain):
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
        if not plan.accept(words, piped):
            return None
    return plan.broad_run()


@dataclass(slots=True)
class _TestPlan:
    runs: list[tuple[list[str], list[str], str]] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    venv: str = ""
    entered: int | None = None
    stash: int = 0  # 1: stashed, 2: and restored

    def accept(self, words: list[str], piped: bool) -> bool:
        found = segment(words)
        if found is not None:
            return self.add_run(words, *found)
        if words[0] == "cd":
            if self.runs or len(words) != 2 or re.search(r"[$~]|^-$", words[1]):
                return False
            self.moved.append(words[1])
        elif words[0] in ("source", "."):
            match = re.fullmatch(r"(.+)/bin/activate", words[-1])
            if self.runs or len(words) != 2 or match is None or "$" in words[1]:
                return False
            self.venv, self.entered = match[1], len(self.moved)
        elif words[:2] == ["git", "stash"]:
            return self.track_stash(words)
        else:
            return _only_reads(words, piped)
        return True

    def add_run(self, words: list[str], runner: str, args: list[str]) -> bool:
        python = python_of(words, self.venv)
        if runner not in ("pytest", "py.test") or python is None:
            return False
        if any(w in _NOT_A_RUN for w in args):
            return True
        read = pytest_options(args)
        if read is None:
            return False
        self.runs.append((*read, python))
        return True

    def track_stash(self, words: list[str]) -> bool:
        what = words[2] if len(words) > 2 and not words[2].startswith("-") else "push"
        if what in ("push", "save") and self.stash in (0, 2):
            self.stash = 1
        elif words[2:] in (["pop"], ["pop", "-q"], ["pop", "--quiet"]) and self.stash == 1:
            self.stash = 2
        elif what not in ("list", "show"):
            return False
        return True

    def broad_run(self) -> Broad | None:
        if not self.runs or self.stash == 1 or any(r[1:] != self.runs[0][1:] for r in self.runs):
            return None  # nothing to say, or runs that differ in more than their targets
        targets = list(dict.fromkeys(t for r in self.runs for t in r[0]))
        known = [t for t in targets if "$" not in t]
        if not self.stash and not any(_wide(r[0]) for r in self.runs):
            return None
        _, options, python = self.runs[0]
        key = " ".join(["stash" if self.stash else "run", *sorted(targets), *options])
        entered = self.entered if self.venv and python.startswith(f"{self.venv}/") else None
        return Broad(key, known, len(known) < len(targets), options, python, self.moved, entered)


def cut(command: str) -> tuple[int, Broad] | None:
    """Where in ``command`` its first broad test run begins, or the `git stash` of a
    comparison, and that run. None when there is none, or when it cannot be told where a shell
    would be at that point."""
    places = ""  # the directories and the environment entered so far
    stash: tuple[int, str] | None = None
    for start, end, after in statements(command):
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
            run = pieces(text)[0][0]
            if stash is not None:
                found = parse(f"{stash[1]}git stash; {run}; git stash pop")
                if found is not None:
                    return stash[0], found
            elif after != "||":
                found = parse(places + run)
                if found is not None:
                    return start, found
    return None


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
    return unredirected(words)


def _only_reads(words: list[str], piped: bool) -> bool:
    if _PYTHON.search(words[0]) and words[1:2] == ["-m"] and words[2:3] in (["mypy"], ["ruff"]):
        words = words[2:]
    head = words[0]
    if re.fullmatch(r"\w+=.*", head, re.S):  # T="..." for a later command, not its environment
        name = head.partition("=")[0]
        return len(words) == 1 and not _KNOWN_VARIABLES.match(head) and name not in os.environ
    if head in ("git", "ruff", "mypy"):
        return _read_only_check(words)
    if head in ("date", "uniq"):  # uniq writes its second file
        prefix = "+" if head == "date" else "-"
        return all(w.startswith(prefix) for w in words[1:])
    if head == "sed":
        return _read_only_sed(words[1:])
    if head == "sort":
        return not any(w.startswith(("-o", "--output")) for w in words)
    if head in ("rm", "tee"):
        return _temporary_files_only(words, piped)
    return head in READERS


def _read_only_check(words: list[str]) -> bool:
    head = words[0]
    if head == "git":
        safe = words[1:2] in (["diff"], ["status"], ["log"], ["show"])
        return safe and not any(w.startswith(("--output", "--ext-diff")) for w in words)
    if head == "ruff":
        return words[1:2] == ["check"] and not any(
            re.match(r"-o|--output|.*fix|--add-noqa", w) for w in words[2:]
        )
    return not any(re.match(r"--\S*(?:report|junit|install)", w) for w in words[1:])


def _read_only_sed(args: list[str]) -> bool:
    scripts = [w for w in args if not w.startswith("-")]
    plain = all(w in ("-n", "-E", "-r", "-nE") for w in args if w.startswith("-"))
    return plain and bool(scripts) and _SED.fullmatch(scripts[0]) is not None


def _temporary_files_only(words: list[str], piped: bool) -> bool:
    paths = [w for w in words[1:] if not w.startswith("-")]
    return (
        bool(paths)
        and all(re.fullmatch(r"/tmp/[\w.*/-]+", p) for p in paths)
        and (not any(".." in p for p in paths) and (words[0] == "rm" or piped))
    )


def _without_substitutions(command: str) -> str | None:
    """``command`` with `$_` for every `$( )`; None when one does more than read."""
    while (match := _SUBSTITUTION.search(command)) is not None:
        for piece, piped in pieces(match[1]):
            words = _checked_words(piece)
            if words is None or (words and not _only_reads(words, piped)):
                return None
        command = f"{command[: match.start()]}$_{command[match.end() :]}"
    return None if "$(" in command else command
