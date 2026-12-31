"""A small project with git and pytest, for the tests of final_check."""

import asyncio
import subprocess
import sys

import pytest

from karox6.tools.baseline import Baseline
from karox6.tools.finalcheck import FinalCheckTool

PY = sys.executable.replace("\\", "/")


LIB = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return b - a\n"


FIXED = LIB.replace("return b - a", "return a - b")


TESTS = (
    "from lib import add\n\n\n"
    "def test_add():\n    assert add(1, 2) == 3\n\n\n"
    "def test_old_bug():\n    assert add(0.1, 0.2) == 0.3\n"  # fails before any change
)


NEW = "\n\ndef test_sub():\n    from lib import sub\n\n    assert sub(3, 1) == 2\n"


def git(ws, *args):
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=ws,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(ctx):
    ws = ctx.workspace
    (ws / "lib.py").write_text(LIB)
    (ws / "tests").mkdir()
    (ws / "tests" / "conftest.py").write_text(
        "import pathlib, sys\nsys.path.insert(0, str(pathlib.Path(__file__).parents[1]))\n"
    )
    (ws / "tests" / "test_lib.py").write_text(TESTS)
    (ws / ".gitignore").write_text("__pycache__/\n")
    git(ws, "init", "-q")
    git(ws, "add", ".")
    git(ws, "commit", "-qm", "base")
    ctx.original = Baseline.snapshot(ws, ctx.session_dir, ctx.shell)
    return ws


def check(ctx, **args):
    args.setdefault("python", PY)
    args.setdefault("related_tests", [])
    args.setdefault("new_tests", [])
    return asyncio.run(FinalCheckTool().run(args, ctx))


def fix(ws, lib=FIXED, tests=TESTS + NEW):
    (ws / "lib.py").write_text(lib)
    (ws / "tests" / "test_lib.py").write_text(tests)


def snapshot(ctx, repo, message="more"):
    git(repo, "add", ".")
    git(repo, "commit", "-qm", message)
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
