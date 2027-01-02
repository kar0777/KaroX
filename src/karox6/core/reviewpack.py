"""One text with a change and the code around it, for a reviewer who gets a single request.

What a reader would open first: the changed functions in full, what they call, who uses them,
and where else the project has the words of the change. Nothing is asked of a model, nothing in
the project or its git index is touched. On 30 recorded changes it took 8,000 tokens on average,
and a strong model told good from bad ones by it better than one that walked through the whole
project (AUC 0.81 against 0.72; `fint3` in the bench repository)."""

from __future__ import annotations

import ast
import re
from collections import Counter, defaultdict
from collections.abc import Container, Iterable
from dataclasses import dataclass
from pathlib import Path

from karox6.core.reviewdiff import DIFF, TEST, Change, hurry, lines_of, read_file, run_git

CAP = 64_000  # characters in all
MAX_READ = 80_000_000  # of a huge project only the first files in the order of their names
SECTIONS = {  # the room of each, in characters
    "THE CHANGED FUNCTIONS, as they are now": 30_000,
    "TESTS THE CHANGE ADDED OR EDITED (diff)": 7_000,
    "WHAT THEY CALL": 14_000,
    "WHO USES THEM": 12_000,
    "WHERE ELSE THE WORDS OF THE CHANGE STAND": 8_000,
}
CHANGED, TESTS, CALLED, USERS, WORDS = SECTIONS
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
        self.lines = lines_of(text)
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
        self.skip = skip
        self.change = Change.read(root, rev, self.new, skip, until)
        self.sources: dict[str, Source] = {}  # everything in Python but the tests
        self.parts: dict[str, list[str]] = defaultdict(list)
        self.shown: dict[str, set[int]] = defaultdict(set)
        self.inside: list[str] = []  # the changed functions

    def text(self) -> str:
        """Empty when nothing was changed."""
        if not (self.change.near or self.change.removed or self.change.moved):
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

    def _read_sources(self) -> None:
        listed = run_git(self.root, "ls-files", "-z", "*.py", until=self.until).split("\0")
        # One of the user's that git did not know may have been committed in this turn.
        names = (n for n in [*listed, *self.new] if n.endswith(".py") and n not in self.skip)
        left = MAX_READ
        for name in sorted({*names, *self.beside}):
            hurry(self.until)
            if (
                name
                and not TEST.search(name)
                and left > 0
                and (text := read_file(self.root / name))
            ):
                self.sources[name] = Source(name, text)
                left -= len(text)

    def _changed(self) -> None:
        room = SECTIONS[CHANGED]
        others = [n for n in self.change.near if n not in self.sources and not TEST.search(n)]
        share = max(6_000, room // max(1, len(others)))
        unseen: list[str] = []
        if moved := self.change.moved:
            listed = "\n".join(moved[:40] + ["(more left out)"] * (len(moved) > 40))
            self.parts[CHANGED].append(f"--- files that are gone or have another name\n{listed}")
        for name, near in self.change.near.items():
            hurry(self.until)
            if TEST.search(name):
                continue
            source = self.sources.get(name)
            if source is None:
                if sum(map(len, self.parts[CHANGED])) <= room:  # one git call for each
                    self.parts[CHANGED].append(_cut(self._diff(8, name), share))
                else:
                    unseen.append(name)
                continue
            for first, last in self._stretches(source, near):
                self.shown[name].update(range(first, last + 1))
                code = source.show(first, last, near)
                self.parts[CHANGED].append(f"--- {name} lines {first}-{last} (+: changed)\n{code}")
        if unseen:  # first: what comes last may be cut off
            listed = ", ".join(unseen[:40]) + ", ..." * (len(unseen) > 40)
            self.parts[CHANGED].insert(0, f"--- changed, too, but not shown here: {listed}")
        if self.change.removed:
            gone = _cut("\n".join(self.change.removed), 5_000)
            self.parts[CHANGED].append("--- lines the change removed\n" + gone)

    def _stretches(self, source: Source, near: set[int]) -> list[tuple[int, int]]:
        """The functions around the changed lines; of a long class only the lines near them."""
        out: list[tuple[int, int]] = []
        for n in sorted(near):
            hurry(self.until)
            around = source.around(n)
            if around is not None:
                self.inside.append(around.names[-1])
            if around is None or (around.is_class and around.last - around.first > 60):
                first, last = max(1, n - 8), min(len(source.lines), n + 8)
            else:
                first, last = around.first, around.last
            while out and first <= out[-1][1] + 1:  # a function around one seen before, too
                before = out.pop()
                first, last = min(first, before[0]), max(last, before[1])
            out.append((first, last))
        return out

    def _diff(self, context: int, *names: str) -> str:
        known = [n for n in names if n not in self.new]
        # With the name it had git shows what was edited in a renamed file, not all of it.
        known += [was for n in known if (was := self.change.before.get(n))]
        out = ""
        if known:
            args = (self.rev, f"-U{context}", "--", *known)
            out = run_git(self.root, *DIFF, *args, until=self.until)
        for name in names:
            if name in self.new:
                text = read_file(self.root / name)[:CAP]
                rows = ["(binary)"] if "\0" in text[:8000] else [f"+{r}" for r in lines_of(text)]
                out += "\n".join([f"new file {name}", *rows, ""])
        return out

    def _tests(self) -> None:
        if tests := [n for n in self.change.near if TEST.search(n)]:
            self.parts[TESTS].append(_cut(self._diff(1, *tests[:60]), SECTIONS[TESTS]))
            if len(tests) > 60:
                self.parts[TESTS].append(f"({len(tests) - 60} more test files)")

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
        # a module that is gone or renamed: who still imports it?
        gone = (n for n in self.change.lost if n.endswith(".py") and not TEST.search(n))
        lost = (Path(name).stem for name in gone)
        return "\n".join([*self.change.removed, *lost, *added])

    def _defined(self, words: set[str]) -> dict[str, list[tuple[Source, Definition]]]:
        out: dict[str, list[tuple[Source, Definition]]] = defaultdict(list)
        for source in self.sources.values():
            hurry(self.until)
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
            hurry(self.until)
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


def _cut(text: str, room: int) -> str:
    """Told, so that nobody takes what is cut off for missing in the change."""
    return text if len(text) <= room else f"{text[:room]}\n(cut)"


def _fit(parts: list[str], room: int) -> list[str]:
    rows = []
    for part in parts:
        if room <= 0:
            rows.append("(more left out)")
            break
        rows.append(_cut(part, room))
        room -= len(part)
    return rows
