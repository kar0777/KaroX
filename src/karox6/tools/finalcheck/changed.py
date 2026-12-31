"""What the change touched: files, and the tests it added or edited."""

from __future__ import annotations

import ast
import contextlib
import re
from pathlib import Path

from karox6.tools.baseline import Baseline, _git
from karox6.tools.files import without_heavy


def has_pytest(workspace: Path) -> bool:
    """Is there anything to run final_check on? Elsewhere the tool would only cost tokens."""
    marks = ("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini", "conftest.py")
    if any((workspace / name).is_file() for name in marks):
        return True
    done = _git(workspace, "ls-files", "--", "*test_*.py", "*_test.py", "*conftest.py", timeout=5)
    return done is not None and done.returncode == 0 and bool(done.stdout)


def changed_paths(base: Baseline) -> list[str]:
    """Files that differ from the session's start: tracked ones and new untracked ones."""
    out: list[str] = []
    for args in (
        ("diff", "--name-only", "-z", base.rev),
        ("ls-files", "-z", "-o", "--exclude-standard", *without_heavy(base.root)),
    ):
        done = _git(base.root, *args)
        if done is not None and done.returncode == 0:
            out += [raw.decode("utf-8", "replace") for raw in done.stdout.split(b"\0") if raw]
    return [p for p in dict.fromkeys(out) if p not in base.untracked]


def changed_tests(base: Baseline, cases: list[str]) -> set[str]:
    """The ``cases`` whose test function the session's start did not have, or not like this."""
    sources: dict[str, tuple[_Source, _Source] | None] = {}
    out = set()
    for case in cases:
        path, _, rest = case.partition("::")
        if path not in sources:
            sources[path] = _both_versions(base, path)
        both = sources[path]
        # None: a new file, or one that did not parse
        if both is None or not _same_test(base, path, rest.split("[", 1)[0], *both):
            out.add(case)
    return out


def _both_versions(base: Baseline, path: str) -> tuple[_Source, _Source] | None:
    done = _git(base.root, "show", f"{base.rev}:{path}")
    if done is not None and done.returncode == 0:
        with contextlib.suppress(OSError, SyntaxError, ValueError):
            now = (base.root / path).read_bytes()
            return _Source(done.stdout), _Source(now)
    return None


def _same_test(base: Baseline, path: str, name: str, old: _Source, new: _Source) -> bool:
    owner, _, test = name.rpartition("::")
    if name in new.functions or owner not in new.classes:
        return old.functions.get(name) == new.functions.get(name)
    # inherited: what its classes in this file say, or the files they come from
    above = new.above(owner)
    if name in old.functions or any(old.frames.get(c) != new.frames[c] for c in above):
        return False
    names = [n for c in above if (n := f"{c}::{test}") in new.functions]
    if any(old.functions.get(n) != new.functions[n] for n in names):
        return False
    return bool(names) or not _defined_in_a_change(base, test, path)


def _defined_in_a_change(base: Baseline, test: str, but: str) -> bool:
    """Does another file the change touched define ``test``?"""
    pattern = re.compile(rf"^\s+(?:async\s+)?def\s+{re.escape(test)}\b", re.M)
    for name in changed_paths(base):
        if name.endswith(".py") and name != but:
            with contextlib.suppress(OSError):
                if pattern.search((base.root / name).read_text("utf-8", "replace")):
                    return True
    return False


def _no_frame(node: ast.stmt) -> bool:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return node.name.startswith("test")
    # a docstring, or the `pass` of a class that had no tests yet
    return isinstance(node, ast.Pass) or (
        isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    )


class _Source:
    """The functions and classes of a file by name (``Class::test``) and what they say,
    without comments and layout. A class without its tests is its frame."""

    def __init__(self, source: bytes) -> None:
        self.functions: dict[str, str] = {}
        self.frames: dict[str, str] = {}
        self.classes: dict[str, list[str]] = {}  # and the names of their bases
        self._read(ast.parse(source), "")

    def _read(self, node: ast.AST, inside: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                self.functions[inside + child.name] = ast.dump(child)
            elif isinstance(child, ast.ClassDef):
                name = inside + child.name
                self.classes[name] = [b.id for b in child.bases if isinstance(b, ast.Name)]
                self._read(child, f"{name}::")
                child.body = [c for c in child.body if not _no_frame(c)]
                self.frames[name] = ast.dump(child)
            elif isinstance(child, ast.If | ast.Try | ast.With):
                self._read(child, inside)

    def above(self, name: str) -> list[str]:
        """The class and those it inherits from in this file."""
        out = [name]
        for one in out:
            out += [b for b in self.classes.get(one, []) if b in self.classes and b not in out]
        return out
