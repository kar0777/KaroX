"""Finds the source files a task is about, so that the model need not search for them.

Plain text ranking (BM25) of the task's words over the tracked files: no index, no model.
``bytes.count`` reads a project of 2 MB in about 0.1 s.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from math import log
from pathlib import Path

from karox6.core.prompt import _git

SHOWN, TERMS, MIN_TERMS, SECONDS, MAX_BYTES = 8, 60, 4, 3.0, 1_000_000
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
    rb"^[ \t]*(?:(?:export|default|pub|public|private|static|async|abstract)\s+)*"
    rb"(?:def|class|func|function|fn|struct|enum|trait|interface|type|const)\s+"
    rb"(?:\([^)\n]*\)\s*)?([A-Za-z_]\w*)",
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


def relevant_files(task: str, workspace: Path) -> str:
    """The files that match the task best, with the lines of the definitions it names. Empty
    when the task says too little or the project takes too long to read."""
    common = set(_COMMON.split())
    words = [w for w in _WORD.findall(task) if w.lower().strip("_") not in common]
    terms = Counter(w.lower().strip("_") for w in words).most_common(TERMS)
    files = _sources(workspace) if len(terms) >= MIN_TERMS else {}
    quoted = _WORD.findall(" ".join(_CODE.findall(task)))
    names = {*quoted, *filter(_CODELIKE.search, words)}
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
    until = time.monotonic() + SECONDS
    files = {}
    for path in (_git(workspace, "ls-files", "-z") or "").split("\0"):
        if not _SOURCE.search(path) or _ASIDE.search(path):
            continue
        if time.monotonic() > until:
            return {}
        full = workspace / path
        try:
            if not full.is_symlink() and full.stat().st_size <= MAX_BYTES:
                files[path] = full.read_bytes()
        except OSError:
            continue
    return files


def _best(
    task: str, terms: list[tuple[str, int]], names: set[str], files: dict[str, bytes]
) -> dict[str, dict[str, int]]:
    """The best files, each with the lines where it defines a name of the task."""
    scores = _bm25(terms, files)
    top = max(scores.values(), default=0.0)
    if not top:
        return {}
    order = sorted(scores, key=scores.__getitem__, reverse=True)[: 5 * SHOWN]
    found = {path: _definitions(files[path], names) for path in order}
    homes = Counter(name for spots in found.values() for name in spots)
    for path, spots in found.items():
        scores[path] += top * (path in task or _module(path) in task)
        scores[path] += top * sum(0.35 / homes[name] for name in spots)
    order.sort(key=scores.__getitem__, reverse=True)
    return {path: found[path] for path in order[:SHOWN]}


def _definitions(text: bytes, names: set[str]) -> dict[str, int]:
    found = {m[1].decode(): m.start(1) for m in _DEFINED.finditer(text)}
    return {n: text.count(b"\n", 0, at) + 1 for n, at in found.items() if n in names}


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
