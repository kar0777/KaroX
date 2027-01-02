"""What a turn changed, read from git, for the reviewer's text (``reviewpack``)."""

from __future__ import annotations

import re
import time
from collections.abc import Container, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from karox6.tools.baseline import git

TEST = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_|_test\.py$|(^|/)conftest\.py$")
SECRET = re.compile(  # files that go to nobody, whatever they hold
    r"(^|/)(\.env[^/]*|id_(rsa|dsa|ecdsa|ed25519)[^/]*"
    r"|[._]netrc|\.npmrc|\.pypirc|\.pgpass|kubeconfig"
    r"|(credentials|secrets?)(\.(json|ya?ml|ini|toml|txt|csv))?)$"
    r"|\.(pem|key|p12|pfx|ppk|jks|keystore|kdbx|tfvars(\.json)?)$",
    re.I,
)
MAX_FILE = 3_000_000
MAX_NOTED = 5_000  # lines of one file: more than any reviewer is shown
DIFF = (  # the same whatever the user's git is told to do
    "--literal-pathspecs", "--no-optional-locks", "-c", "core.quotePath=false", "diff", "-M",
    "--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
    "--inter-hunk-context=0", "--submodule=short",
)  # fmt: skip
_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(slots=True)
class Change:
    """What differs from the commit ``rev``, by file."""

    lines: dict[str, set[int]] = field(default_factory=dict)  # added ones, as they are now
    near: dict[str, set[int]] = field(default_factory=dict)  # those next to a removal, too
    removed: list[str] = field(default_factory=list)  # outside tests
    moved: list[str] = field(default_factory=list)  # files that are gone or have another name
    lost: list[str] = field(default_factory=list)  # the names they had
    before: dict[str, str] = field(default_factory=dict)  # of a renamed file: now -> then

    @classmethod
    def read(
        cls,
        root: Path,
        rev: str,
        new: Iterable[str],
        skip: Container[str] = (),
        until: float = float("inf"),
    ) -> Change:
        """``new``: files git does not know yet; ``skip``: not part of the change."""
        out = cls()
        _Reader(out, skip).read(run_git(root, *DIFF, rev, "-U0", until=until))
        for name in new:
            hurry(until)
            # of other files than Python whole ones are shown, whatever lines are noted
            rows = len(lines_of(read_file(root / name))) if name.endswith(".py") else 1
            for number in range(1, min(rows, MAX_NOTED) + 1):
                out.note(name, number)
        names = sorted((n for n in out.near if _told(n, skip)), key=lambda n: (n[-3:] != ".py", n))
        out.near = {n: out.near[n] for n in names}
        out.lines = {n: out.lines[n] for n in names if n in out.lines}
        return out

    def note(self, name: str, number: int, added: bool = True) -> None:
        noted = self.near.setdefault(name, set()) if name else set()
        if not name or len(noted) >= MAX_NOTED:  # the file is gone, or was generated
            return
        noted.add(number)
        if added:
            self.lines.setdefault(name, set()).add(number)

    def gone(self, name: str, how: str, skip: Container[str]) -> None:
        if name and _told(name, skip):
            self.moved.append(f"{name}: {how}")
            self.lost.append(name)


class _Reader:
    """Goes through the output of ``git diff -U0``."""

    def __init__(self, out: Change, skip: Container[str]) -> None:
        self.out, self.skip = out, skip
        self.name = self.was = ""  # of the file now and before
        self.number = self.left = 0  # the line in the new file; rows left of the hunk

    def read(self, diff: str) -> None:
        for row in diff.split("\n"):
            if self.left:  # inside a hunk: a line may look like a header
                self._line(row)
            else:
                self._header(row)

    def _line(self, row: str) -> None:
        if row[:1] in "+-":
            self.left -= 1
        if row[:1] == "+":
            self.out.note(self.name, self.number)
            self.number += 1
        elif row[:1] == "-" and not TEST.search(self.was) and _told(self.was, self.skip):
            self.out.removed.append(row[1:].rstrip("\r"))

    def _header(self, row: str) -> None:
        if row.startswith("diff --git "):
            # Of a file without rows (empty, binary) the only place with its name, twice.
            both = row[len("diff --git ") :]
            self.name, self.was = "", _name("--- " + both[: len(both) // 2])
        elif row.startswith("deleted file mode"):
            self.out.gone(self.was, "deleted", self.skip)
        elif row.startswith("rename from "):
            self.was = _unquoted(row[len("rename from ") :])
        elif row.startswith("rename to "):
            self.name = _unquoted(row[len("rename to ") :])
            self.out.gone(self.was, f"now {self.name}", self.skip)
            if _told(self.was, self.skip):
                self.out.before[self.name] = self.was
        elif row.startswith("Binary files "):
            self.out.note(self.name or self.was, 1, added=False)
        elif row.startswith("--- "):
            self.was = _name(row)
        elif row.startswith("+++ "):
            self.name = _name(row)
            self.was = self.was or self.name
        elif found := _HUNK.match(row):
            gone, self.number, added = int(found[1] or 1), int(found[2]), int(found[3] or 1)
            self.left = gone + added
            if not added:
                self.out.note(self.name, self.number, added=False)


def hurry(until: float) -> None:
    if time.monotonic() > until:
        raise TimeoutError("the project is too large to pack in time")


def _told(name: str, skip: Container[str]) -> bool:
    return name not in skip and not SECRET.search(name)


def _name(row: str) -> str:
    """The file of a ``---`` or ``+++`` line ("" for /dev/null); git ends odd names with a tab."""
    name = _unquoted(row[4:])
    return name[2:] if name[:2] in ("a/", "b/") else ""


def _unquoted(name: str) -> str:
    """Git puts a name with a quote, a backslash or a tab in quotes and escapes these."""
    name = name.rstrip("\t\r")
    if name[:1] != '"':
        return name
    return re.sub(r"\\(.)", lambda m: {"t": "\t", "n": "\n"}.get(m[1], m[1]), name.strip('"'))


def run_git(root: Path, *args: str, until: float = float("inf")) -> str:
    done = git(root, *args, timeout=min(30.0, max(1.0, until - time.monotonic())))
    if done is None or done.returncode:
        raise OSError(f"git {next(a for a in args if a in ('diff', 'ls-files'))} failed")
    return done.stdout.decode("utf-8", "replace")


def lines_of(text: str) -> list[str]:
    """As git and Python count them: ``splitlines`` ends a line at a form feed, too."""
    lines = text.split("\n")
    return lines[:-1] if not lines[-1] else lines


def read_file(path: Path) -> str:
    try:
        if path.is_symlink():  # what it leads to may be a file git is told to leave out
            return f"(a link to {path.readlink().as_posix()})"
        return path.read_text("utf-8-sig", "replace") if path.stat().st_size < MAX_FILE else ""
    except OSError:
        return ""
