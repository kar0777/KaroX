"""Whether a shell command runs a whole test suite, and which one."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from karox6.tools.broad_words import (
    _options,
    _pieces,
    _python,
    _segment,
    _statements,
    _unredirected,
)

if TYPE_CHECKING:
    pass


import os
import shlex
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass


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
_READERS = {"echo", "true", "pwd", "sleep", "ls", "cat", "head", "tail", "grep"}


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
