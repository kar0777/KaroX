"""What KaroX finds out by itself before the model starts: the source files a task is about,
the tools of the project that are not installed and the earlier sessions in the project.

The files come from a plain text ranking (BM25) of the task's words over the tracked files:
no index, no model. ``bytes.count`` reads a project of 2 MB in about 0.1 s.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from collections import Counter
from contextlib import suppress
from math import log
from pathlib import Path
from stat import S_ISREG

from karox6.core.prompt import _git
from karox6.core.rules import touched
from karox6.core.store import recent_sessions

SESSIONS = 5
SHOWN, TERMS, MIN_TERMS = 8, 60, 4
SECONDS, FILE_BYTES, ALL_BYTES = 3.0, 1_000_000, 40_000_000
_SOURCE = re.compile(
    r"\.(pyi?|[mc]?[jt]sx?|go|rs|java|kt|scala|rb|php|cs|swift|vue|svelte|sql|c|cc|cpp|hh?|hpp)$"
)
_ASIDE = re.compile(
    r"(^|/)(tests?|testing|__tests__|specs?|e2e|benchmarks?|examples?|docs?)/"
    r"|(^|/)(test_|conftest)|[._](test|spec)\.",
    re.I,
)
_WORD = re.compile(r"[A-Za-z_]\w{2,}")
_CODELIKE = re.compile(r"\w_\w|[a-z][A-Z]")  # snake_case, camelCase
_CODE = re.compile(r"`[^`\n]+`")
_DEFINED = re.compile(
    rb"^[ \t]*(?:(?:export|default|pub|public|private|static|async|abstract)[ \t]+)*"
    rb"(?:def|class|func|function|fn|struct|enum|trait|interface|type|const)[ \t]+"
    rb"(?:\([^)\n]*\)[ \t]*)?([A-Za-z_]\w*)",
    re.M,
)
_COMMON = """
the and for with that this from when not are should must only into have has was were will can
its which each than then also does any all but use used using new one two none true false self
return import def class str int list dict bool code file files test tests function method value
values type types name same instead would could been there their these those where while still
both other such like after before without within between existing current currently add added
make makes behavior behaviour issue expected actual example support default case cases set get
data error errors returns call calls called pass passed run running
"""


_SETUP = ("pyproject.toml", "setup.cfg", "tox.ini", ".pre-commit-config.yaml", "Makefile")
_TOOLS = ("pytest", "ruff", "mypy", "pyright", "black", "flake8", "tox", "uv", "pre-commit")


def head_start(task: str, workspace: Path, home: Path, session_id: str) -> str:
    """The note for the model with the first message of a session."""
    notes = [relevant_files(task, workspace), earlier_work(home, workspace, session_id)]
    if notes[0] and (missing := missing_tools(workspace)):
        notes.insert(1, f"Tools of the project that are not installed: {', '.join(missing)}.")
    return "\n".join(filter(None, notes))


def earlier_work(home: Path, workspace: Path, session_id: str) -> str:
    """The project's last sessions: the day, the task and the files they changed."""
    lines = []
    for name, asked in recent_sessions(home, SESSIONS + 1, workspace):
        path = home / "sessions" / name / "session.jsonl"
        if name == session_id or not asked:
            continue
        files = ", ".join(_edited(path, workspace)[:6])
        lines.append(f"- {name[:8]} {asked!r}" + (f", worked on {files}" if files else ""))
    title = f"Earlier sessions in this project, newest first (whole: {home / 'sessions'}):"
    return "\n".join([title, *lines[:SESSIONS]]) if lines else ""


def _edited(session: Path, workspace: Path) -> list[str]:
    files: dict[str, None] = {}
    with suppress(OSError), session.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if '"tool_calls"' in line:
                with suppress(ValueError, KeyError, TypeError, AttributeError):
                    for call in json.loads(line)["message"]["tool_calls"]:
                        if call["name"] in ("edit", "write", "apply_patch"):
                            paths = touched(call["name"], json.loads(call["arguments"]))
                            files.update(dict.fromkeys(_short(p, workspace) for p in paths))
    return list(files)


def _short(path: str, workspace: Path) -> str:
    with suppress(ValueError):
        return Path(path).relative_to(workspace).as_posix()
    return path


def missing_tools(workspace: Path) -> list[str]:
    setup = b"\n".join(_read(workspace / name) or b"" for name in _SETUP).decode("utf-8", "replace")
    local = [workspace / venv / sub for venv in (".venv", "venv") for sub in ("bin", "Scripts")]
    path = os.pathsep.join([*map(str, local), os.environ.get("PATH", "")])
    return [
        tool
        for tool in _TOOLS
        if re.search(rf"(?<![\w-]){tool}(?![\w-])", setup) and not shutil.which(tool, path=path)
    ]


def relevant_files(task: str, workspace: Path) -> str:
    """The files that match the task best, with the lines of the definitions it names. Empty
    when the task says too little or the project takes too long to read."""
    common = {"", *_COMMON.split()}
    words = [w for w in _WORD.findall(task) if w.lower().strip("_") not in common]
    terms = Counter(w.lower().strip("_") for w in words).most_common(TERMS)
    quoted = _WORD.findall(" ".join(_CODE.findall(task)))
    names = {*quoted, *filter(_CODELIKE.search, words)}
    files = _sources(workspace) if names or len(terms) >= MIN_TERMS else {}
    lines = []
    for path, spots in _best(task, terms, names, files).items():
        named = ", ".join(f"{name} {line}" for name, line in list(spots.items())[:6])
        lines.append(f"- {path} ({named})" if named else f"- {path}")
    if not lines:
        return ""
    title = "Files that match the words of the task (text search by KaroX, may be incomplete):"
    return "\n".join([title, *lines])


def _sources(workspace: Path) -> dict[str, bytes]:
    """The tracked source files; none when they cannot all be read in time."""
    until, room = time.monotonic() + SECONDS, ALL_BYTES
    files = {}
    for path in (_git(workspace, "ls-files", "-z") or "").split("\0"):
        if not _SOURCE.search(path) or _ASIDE.search(path):
            continue
        if (text := _read(workspace / path)) is not None:
            files[path] = text
            room -= len(text)
        if room < 0 or time.monotonic() > until:
            return {}
    return files


def _read(path: Path) -> bytes | None:
    """A plain file of a usual size: no link, no pipe."""
    with suppress(OSError):
        info = path.lstat()
        if S_ISREG(info.st_mode) and info.st_size <= FILE_BYTES:
            return path.read_bytes()
    return None


def _best(
    task: str, terms: list[tuple[str, int]], names: set[str], files: dict[str, bytes]
) -> dict[str, dict[str, int]]:
    """The best files, each with the lines where it defines a name of the task."""
    scores = _bm25(terms, files)
    top = max(scores.values(), default=0.0) or 1.0
    for path in files:
        scores[path] += top * (_named(path, task) or _named(_module(path), task))
    order = sorted(scores, key=scores.__getitem__, reverse=True)[: 5 * SHOWN]
    found = {path: _definitions(files[path], names) for path in order}
    homes = Counter(name for spots in found.values() for name in spots)
    for path, spots in found.items():
        scores[path] += top * sum(0.35 / homes[name] for name in spots)
    order.sort(key=scores.__getitem__, reverse=True)
    return {path: found[path] for path in order[:SHOWN] if scores[path]}


def _named(name: str, task: str) -> bool:
    return name in task and bool(re.search(rf"(?<![\w.-]){re.escape(name)}(?!\w)", task))


def _definitions(text: bytes, names: set[str]) -> dict[str, int]:
    found: dict[str, int] = {}
    for match in _DEFINED.finditer(text) if names else ():
        if (name := match[1].decode()) in names and name not in found:
            found[name] = text.count(b"\n", 0, match.start(1)) + 1
    return found


def _bm25(terms: list[tuple[str, int]], files: dict[str, bytes]) -> dict[str, float]:
    scores = dict.fromkeys(files, 0.0)
    mean = sum(map(len, files.values())) / max(len(files), 1)
    lower = {path: text.lower() for path, text in files.items()}
    for term, wanted in terms:
        word = term.encode()
        counts = {path: n for path, text in lower.items() if (n := text.count(word))}
        rarity = log(1 + (len(files) - len(counts) + 0.5) / (len(counts) + 0.5))
        weight = rarity * min(wanted, 4) ** 0.5
        for path, n in counts.items():
            scores[path] += weight * 2.2 * n / (n + 0.48 + 0.72 * len(files[path]) / mean)
        for path in files:
            scores[path] += weight * 3 * (term in path.lower())
    return scores


def _module(path: str) -> str:
    """``src/pkg/io.py`` as a task names it: ``pkg.io``; the path itself for a lone file."""
    dotted = path.rpartition(".")[0].removeprefix("src/").replace("/", ".")
    return dotted if "." in dotted else path
