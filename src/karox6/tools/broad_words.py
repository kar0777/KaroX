"""Shell text cut into statements, pieces and options."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass
    pass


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
# pytest options. Reports: final_check has its own. Flags and values are passed on.
_REPORT = {"--tb", "--durations", "--color", "--maxfail"}
_FLAGS = {"--no-cov", "--forked", "--strict-markers", "--runslow", "--run-slow"}
_REPORT_FLAGS = {"--no-header", "--no-summary", "--verbose", "--quiet", "--exitfirst"}
_VALUES = {"-p", "-c", "-o", "-n", "-W", "-m", "--ignore", "--ignore-glob", "--deselect"}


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
    from karox6.tools.finalcheck.targets import PYTHON_CMD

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
