"""What pytest is asked to run: files, node ids, options and the interpreter."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from karox6.tools.base import ToolContext
from karox6.tools.baseline import DROP_OPTIONS, TAKES_VALUE, _inside

_PYTHON = r"(?:[\w.:~+\\/-]*[\\/])?(?:python|pypy)[\w.]*"
# only options may stand between `run` and the interpreter: `uv run rm x python` runs rm
_LAUNCHER = (
    r"(?:uv|poetry|pdm|hatch|pipenv|rye|pixi|conda|mamba|micromamba) run"
    r"(?: (?:--?(?:group|extra|with|package|project|python|environment|env|name|prefix|p|n|e)"
    r"[ =][\w.:=@/\[\],-]+|--?[\w-]+))* "
)
PYTHON_CMD = re.compile(rf"(?:{_LAUNCHER})?{_PYTHON}")
_INTERPRETER_FILE = re.compile(r"(?:python|pypy)[\w.]*", re.I)
_TEST_FILE = re.compile(r"(?:test_.*|.*_test|tests|conftest)\.py")
# the second: the file is there but does not import
NOT_FOUND = re.compile(r"^ERROR: (not found:|found no collectors for) (.+)$", re.M)


def targets_of(raw: Any) -> list[str]:
    return [t for item in raw or [] if (t := str(item).strip())]


def interpreter(python: str, ctx: ToolContext, cwd: Path) -> list[str] | None:
    """The command's words. A relative path becomes absolute: the snapshot has no .venv."""
    for path in (Path(os.path.normpath(cwd / python)), ctx.resolve(python)):
        names = [path, path.with_name(f"{path.name}.exe")] if os.name == "nt" else [path]
        for file in names:
            if _INTERPRETER_FILE.fullmatch(file.name) and file.is_file():
                return [str(file)]
    return python.split() if PYTHON_CMD.fullmatch(python) else None


def all_results(options: list[str]) -> list[str]:
    """Without the options that stop at the first failure: every test needs an outcome."""
    out: list[str] = []
    skip = False
    for option in options:
        if skip or option in ("-x", "--exitfirst", "--maxfail"):
            skip = option == "--maxfail" and not skip
        elif re.fullmatch(r"-[qvsl]*x[qvslx]*", option):
            out += [kept] if (kept := option.replace("x", "")) != "-" else []
        elif not option.startswith("--maxfail="):
            out.append(option)
    return out


def from_here(target: str, cwd: Path, ctx: ToolContext) -> str:
    """An absolute target as a relative one: run in the snapshot it must mean its copy."""
    file, sep, rest = target.partition("::")
    if not Path(file).is_absolute() and not file.startswith(("/", "~")):
        return target
    path = ctx.resolve(file)
    homes = [ctx.workspace, cwd, *([ctx.original.root] if ctx.original is not None else [])]
    if all(_inside(path, home) is None for home in homes):
        return target
    try:
        return Path(os.path.relpath(path.resolve(), cwd.resolve())).as_posix() + sep + rest
    except ValueError:  # another drive
        return target


def plain_options(options: list[str]) -> list[str]:
    """For runs that name their tests: without the options that select or report tests."""
    out: list[str] = []
    kept = value = False  # the last option was kept; it waits for its value
    for option in options:
        if value or not option.startswith("-"):
            tests = "test" in option.lower() and Path(option).exists()
            if kept and (value or not tests):  # `--reactor none`
                out.append(option)
            kept = value = False
            continue
        name = option.split("=", 1)[0] if option.startswith("--") else option[:2]
        attached = "=" in option if option.startswith("--") else len(option) > 2
        kept = name not in DROP_OPTIONS
        value = name in TAKES_VALUE and not attached
        if kept:
            out.append(option)
    return out


def node_id(target: str, cwd: Path, root: Path) -> str:
    """A pytest target given in ``cwd`` as an id from ``root``; "" when it lies outside."""
    file, sep, rest = target.partition("::")
    rel = _inside(cwd / file, root)
    return "" if rel is None else rel.as_posix() + sep + rest


def not_found(text: str, tree: Path) -> dict[str, str]:
    """Ids pytest could not collect: absent, or bad where the file does not import."""
    out = {}
    for kind, target in NOT_FOUND.findall(text):
        found = node_id(target.strip(), tree, tree)
        if found:
            out[found] = "absent" if kind == "not found:" else "bad"
    return out


def _usual(file: Path) -> bool:
    """Would pytest find ``file`` by itself when it is given the directory?"""
    return file.suffix != ".py" or _TEST_FILE.fullmatch(file.name) is not None


def merged(new: list[str], related: list[str], cwd: Path) -> list[str]:
    """All targets once: a test named twice (its id and its directory) would run twice."""
    named = list(dict.fromkeys([*new, *related]))
    places = []
    for target in named:
        file, _, inner = target.partition("::")
        places.append((Path(os.path.normpath(cwd / file)), inner))
    return [
        target
        for i, target in enumerate(named)
        if not any(
            _covers(other, places[i]) and (other != places[i] or j < i)
            for j, other in enumerate(places)
            if j != i
        )
    ]


def _covers(wide: tuple[Path, str], narrow: tuple[Path, str]) -> bool:
    """Does pytest run ``narrow`` anyway when it is given ``wide``?"""
    (place, inner), (file, rest) = wide, narrow
    if file == place:
        return not inner or rest == inner or rest.startswith((f"{inner}::", f"{inner}["))
    return not inner and place in file.parents and _usual(file)


def belongs(path: Path, test: Path) -> bool:
    """Is the changed ``path`` part of the tests around ``test`` (a file or directory)?
    Everything under its tests directory is, and test files and conftest.py next to it or
    above; the rest is the change itself (`django/test/client.py`, `pkg/test_helpers.py`)."""
    parts = test.parts if not test.suffix else test.parts[:-1]
    # `test` and `testing` inside a package are often code of the project
    top = parts.index("tests") + 1 if "tests" in parts else 0
    if not top and parts and parts[0] in ("test", "testing"):
        top = 1
    if top and path.is_relative_to(Path(*parts[:top])):
        return True
    if path.name == "conftest.py":
        return Path(*parts).is_relative_to(path.parent)
    return path.parent == Path(*parts) and _TEST_FILE.fullmatch(path.name) is not None
