"""One text with a change and the code around it, for a reviewer who gets a single request.

What a reader would open first: the changed functions in full, what they call, who uses them,
and where else the project has the words of the change. Nothing is asked of a model, nothing in
the project or its git index is touched. On 30 recorded changes it took 8,000 tokens on average,
and a strong model told good from bad ones by it better than one that walked through the whole
project (AUC 0.81 against 0.72; `fint3` in the bench repository)."""

from __future__ import annotations

import ast
import re
import time
from collections import Counter, defaultdict
from collections.abc import Container, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from karox6.tools.baseline import git

CAP = 64_000  # characters in all
TEST = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_|_test\.py$|(^|/)conftest\.py$")
SECRET = re.compile(  # files that go to nobody, whatever they hold
    r"(^|/)(\.env[^/]*|id_(rsa|dsa|ecdsa|ed25519)[^/]*"
    r"|credentials(\.(json|ya?ml|ini|toml|txt|csv))?)$|\.(pem|key|p12|pfx)$",
    re.I,
)
MAX_FILE = 3_000_000
MAX_READ = 80_000_000  # of a huge project only the first files in the order of their names
SECTIONS = {  # the room of each, in characters
    "THE CHANGED FUNCTIONS, as they are now": 30_000,
    "TESTS THE CHANGE ADDED OR EDITED (diff)": 7_000,
    "WHAT THEY CALL": 14_000,
    "WHO USES THEM": 12_000,
    "WHERE ELSE THE WORDS OF THE CHANGE STAND": 8_000,
}
CHANGED, TESTS, CALLED, USERS, WORDS = SECTIONS
DIFF = (  # the same whatever the user's git is told to do
    "--no-optional-locks", "-c", "core.quotePath=false", "diff", "--no-color", "--no-ext-diff",
    "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", "--inter-hunk-context=0",
)  # fmt: skip
_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]{3,}")
# words of every program
_DULL = frozenset(
    re.findall(
        r"\w+",
        """
self None True False return import from class else elif except raise with yield async await
assert lambda pass break continue isinstance getattr setattr hasattr print list dict tuple str
int float bool bytes object type super range enumerate zip sorted reversed filter open repr
format items keys values append extend update join split strip get name value data result args
kwargs path line lines text index count node table column columns key test tests this that when
then not and
""",
    )
)


@dataclass(slots=True)
class Definition:
    first: int
    last: int
    names: list[str]  # the classes and functions around it, then its own
    is_class: bool


class Source:
    """A Python file and which lines each of its definitions takes."""

    def __init__(self, name: str, text: str) -> None:
        self.name, self.text = name, text
        self.lines = _lines(text)
        self._definitions: list[Definition] | None = None

    @property
    def definitions(self) -> list[Definition]:
        if self._definitions is None:
            self._definitions = []
            try:
                self._walk(ast.parse(self.text), [])
            except (SyntaxError, ValueError, RecursionError):
                self._definitions = []
        return self._definitions

    def _walk(self, node: ast.AST, outer: list[str]) -> None:
        assert self._definitions is not None
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                first = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                last, names = child.end_lineno or first, [*outer, child.name]
                is_class = isinstance(child, ast.ClassDef)
                self._definitions.append(Definition(first, last, names, is_class))
                self._walk(child, names)
            else:
                self._walk(child, outer)

    def around(self, line: int) -> Definition | None:
        """The innermost definition that holds ``line``."""
        held = [d for d in self.definitions if d.first <= line <= d.last]
        return max(held, key=lambda d: d.first, default=None)

    def show(self, first: int, last: int, marks: Iterable[int] = (), room: int = 120) -> str:
        """These lines with their numbers; of a long stretch the head and what is marked."""
        marks, rows, size = set(marks), list[str](), 0
        long, reach = last - first > room, room // 4
        near = {n for m in marks for n in range(m - reach + 1, m + reach)} if long else set()
        for n in range(first, last + 1):
            if size > CAP:  # no section has room for more
                break
            if long and n >= first + 12 and n not in near:
                if rows[-1] != "      ...":
                    rows.append("      ...")
                continue
            rows.append(f"{n:5}{'+' if n in marks else ' '} {self.lines[n - 1]}")
            size += len(rows[-1])
        return "\n".join(rows)


@dataclass(slots=True)
class Change:
    """What differs from the commit ``rev``, by file."""

    lines: dict[str, set[int]] = field(default_factory=dict)  # added ones, as they are now
    near: dict[str, set[int]] = field(default_factory=dict)  # those next to a removal, too
    removed: list[str] = field(default_factory=list)  # outside tests

    @classmethod
    def read(cls, root: Path, rev: str, new: Iterable[str], skip: Container[str] = ()) -> Change:
        """``new``: files git does not know yet; ``skip``: not part of the change."""
        out, name, was, number, left = cls(), "", "", 0, 0
        for row in _git(root, *DIFF, rev, "-U0").split("\n"):
            if left:  # inside a hunk: a line may look like a header
                if row[:1] in "+-":
                    left -= 1
                if row[:1] == "+":
                    out._note(name, number)
                    number += 1
                elif row[:1] == "-" and not TEST.search(was) and _told(was, skip):
                    out.removed.append(row[1:].rstrip("\r"))
            elif row.startswith("--- "):
                was = _name(row)
            elif row.startswith("+++ "):
                name = _name(row)
                was = was or name
            elif found := _HUNK.match(row):
                gone, number, added = int(found[1] or 1), int(found[2]), int(found[3] or 1)
                left = gone + added
                if not added:
                    out._note(name, number, added=False)
        for name in new:
            for number in range(1, len(_lines(_read(root / name))) + 1):
                out._note(name, number)
        names = sorted((n for n in out.near if _told(n, skip)), key=lambda n: (n[-3:] != ".py", n))
        out.near = {n: out.near[n] for n in names}
        out.lines = {n: out.lines[n] for n in names if n in out.lines}
        return out

    def _note(self, name: str, number: int, added: bool = True) -> None:
        if not name:  # the file is gone
            return
        self.near.setdefault(name, set()).add(number)
        if added:
            self.lines.setdefault(name, set()).add(number)


def _told(name: str, skip: Container[str]) -> bool:
    return name not in skip and not SECRET.search(name)


def _name(row: str) -> str:
    """The file of a ``---`` or ``+++`` line ("" for /dev/null); git ends odd names with a tab."""
    name = row[4:].rstrip("\t\r").strip('"')
    return name[2:] if name[:2] in ("a/", "b/") else ""


def _git(root: Path, *args: str) -> str:
    done = git(root, *args)
    if done is None or done.returncode:
        raise OSError(f"git {next(a for a in args if a in ('diff', 'ls-files'))} failed")
    return done.stdout.decode("utf-8", "replace")


def _lines(text: str) -> list[str]:
    """As git and Python count them: ``splitlines`` ends a line at a form feed, too."""
    lines = text.split("\n")
    return lines[:-1] if not lines[-1] else lines


def _read(path: Path) -> str:
    try:
        return path.read_text("utf-8", "replace") if path.stat().st_size < MAX_FILE else ""
    except OSError:
        return ""


class Pack:
    """``until``: when to give up (``time.monotonic``), with a ``TimeoutError``. ``beside``:
    Python files git does not know which are not part of the change."""

    def __init__(
        self,
        root: Path,
        rev: str,
        new: Iterable[str],
        *,
        skip: Container[str] = (),
        until: float = float("inf"),
        beside: Iterable[str] = (),
    ) -> None:
        self.root, self.rev, self.new, self.until = root, rev, sorted(new), until
        self.beside = list(beside)
        self.change = Change.read(root, rev, self.new, skip)
        self.sources: dict[str, Source] = {}  # everything in Python but the tests
        self.parts: dict[str, list[str]] = defaultdict(list)
        self.shown: dict[str, set[int]] = defaultdict(set)
        self.inside: list[str] = []  # the changed functions

    def text(self) -> str:
        """Empty when nothing was changed."""
        if not self.change.near and not self.change.removed:
            return ""
        self._read_sources()
        self._changed()
        self._tests()
        self._called()
        self._users()
        self._words()
        out = []
        for head, room in SECTIONS.items():
            rows = _fit(self.parts[head], room)
            if rows:
                out.append(f"=== {head}\n\n" + "\n\n".join(rows))
        return "\n\n\n".join(out)[:CAP]

    def _hurry(self) -> None:
        if time.monotonic() > self.until:
            raise TimeoutError("the project is too large to pack in time")

    def _read_sources(self) -> None:
        names = _git(self.root, "ls-files", "-z", "*.py").split("\0")
        left = MAX_READ
        for name in sorted({*names, *self.beside, *(n for n in self.new if n.endswith(".py"))}):
            self._hurry()
            if name and not TEST.search(name) and left > 0 and (text := _read(self.root / name)):
                self.sources[name] = Source(name, text)
                left -= len(text)

    def _changed(self) -> None:
        for name, near in self.change.near.items():
            if TEST.search(name):
                continue
            source = self.sources.get(name)
            if source is None:
                self.parts[CHANGED].append(self._diff(8, name)[:6000])
                continue
            for first, last in self._stretches(source, near):
                self.shown[name].update(range(first, last + 1))
                code = source.show(first, last, near)
                self.parts[CHANGED].append(f"--- {name} lines {first}-{last} (+: changed)\n{code}")
        if self.change.removed:
            gone = "\n".join(self.change.removed)[:5000]
            self.parts[CHANGED].append("--- lines the change removed\n" + gone)

    def _stretches(self, source: Source, near: set[int]) -> list[tuple[int, int]]:
        """The functions around the changed lines; of a long class only the lines near them."""
        out: list[tuple[int, int]] = []
        for n in sorted(near):
            self._hurry()
            around = source.around(n)
            if around is not None:
                self.inside.append(around.names[-1])
            if around is None or (around.is_class and around.last - around.first > 60):
                first, last = max(1, n - 8), min(len(source.lines), n + 8)
            else:
                first, last = around.first, around.last
            if out and first <= out[-1][1] + 1:
                out[-1] = (out[-1][0], max(out[-1][1], last))
            else:
                out.append((first, last))
        return out

    def _diff(self, context: int, *names: str) -> str:
        known = [n for n in names if n not in self.new]
        out = _git(self.root, *DIFF, self.rev, f"-U{context}", "--", *known) if known else ""
        for name in names:
            if name in self.new:
                text = _read(self.root / name)[:CAP]
                rows = ["(binary)"] if "\0" in text[:8000] else [f"+{r}" for r in _lines(text)]
                out += "\n".join([f"new file {name}", *rows, ""])
        return out

    def _tests(self) -> None:
        if tests := [n for n in self.change.near if TEST.search(n)]:
            self.parts[TESTS].append(self._diff(1, *tests)[:7000])

    def _called(self) -> None:
        """Definitions of what the changed functions call; first what the change itself names."""
        bodies = "\n".join(
            self.sources[name].lines[n - 1] for name in self.shown for n in sorted(self.shown[name])
        )
        calls = Counter(re.findall(r"(\w+)\s*\(", bodies))
        named = set(re.findall(r"\w+", self._new_words()))
        where = self._defined({w for w in calls if w not in _DULL})
        for word, _ in sorted(calls.items(), key=lambda c: (c[0] not in named, c[1])):
            places = where.get(word, [])
            if not 1 <= len(places) <= 3:  # a name of everywhere says nothing
                continue
            for source, found in places[:2]:
                shown = self.shown[source.name]
                if found.first in shown:
                    continue
                last = min(found.last, found.first + (25 if found.is_class else 45))
                shown.update(range(found.first, last + 1))
                head = f"--- {source.name} lines {found.first}-{last}: {'.'.join(found.names)}"
                self.parts[CALLED].append(f"{head}\n{source.show(found.first, last)}")

    def _new_words(self) -> str:
        added = [
            source.lines[n - 1]
            for name, lines in sorted(self.change.lines.items())
            if (source := self.sources.get(name))
            for n in sorted(lines)
            if n <= len(source.lines)
        ]
        return "\n".join([*self.change.removed, *added])

    def _defined(self, words: set[str]) -> dict[str, list[tuple[Source, Definition]]]:
        out: dict[str, list[tuple[Source, Definition]]] = defaultdict(list)
        for source in self.sources.values():
            self._hurry()
            if words.isdisjoint(re.findall(r"\b(?:def|class)\s+(\w+)", source.text)):
                continue  # not parsed: of a large project that is most of it
            for found in source.definitions:
                if found.names[-1] in words:
                    out[found.names[-1]].append((source, found))
        return out

    def _places(self, words: Iterable[str]) -> dict[str, list[tuple[Source, int]]]:
        """Where each of the words stands, outside of what is shown already."""
        wanted = frozenset(words)
        out: dict[str, list[tuple[Source, int]]] = {w: [] for w in wanted}
        for source in self.sources.values():
            self._hurry()
            if wanted.isdisjoint(re.findall(r"\w+", source.text)):
                continue
            for n, line in enumerate(source.lines, 1):
                if n not in self.shown[source.name]:
                    for word in wanted.intersection(re.findall(r"\w+", line)):
                        out[word].append((source, n))
        return out

    def _users(self) -> None:
        words = list(dict.fromkeys(w for w in reversed(self.inside) if not w.startswith("__")))
        places = self._places(words)
        for word in words:
            found = [(s, n) for s, n in places[word] if n not in self.shown[s.name]]
            if len(found) > 60:
                continue
            for source, n in found[:8]:
                shown = self.shown[source.name]
                if source.lines[n - 1].strip().startswith(("import", "from")) or n in shown:
                    continue
                around = source.around(n)
                top, end = (around.first, around.last) if around else (1, len(source.lines))
                first, last = max(top, n - 10), min(end, n + 8)
                shown.update(range(first, last + 1))
                who = ".".join(around.names) if around else "module"
                head = f"--- {source.name} lines {first}-{last}: {who} uses {word}"
                self.parts[USERS].append(f"{head}\n{source.show(first, last)}")

    def _words(self) -> None:
        """Rare words of the change elsewhere: a sibling that needs the same change."""
        words = dict.fromkeys(_WORD.findall(self._new_words()))
        words = {w: None for w in words if w not in _DULL and w not in self.inside}
        places = self._places(words)
        few = [w for w in words if 1 <= len(places[w]) <= 12]
        for word in sorted(few, key=lambda w: len(places[w]))[:40]:
            rows = (f"  {s.name}:{n}: {s.lines[n - 1].strip()[:140]}" for s, n in places[word])
            self.parts[WORDS].append(f"{word}:\n" + "\n".join(rows))


def _fit(parts: list[str], room: int) -> list[str]:
    rows = []
    for part in parts:
        if room <= 0:
            rows.append("(more left out)")
            break
        rows.append(part[:room] + ("\n(cut)" if len(part) > room else ""))
        room -= len(part)
    return rows
