"""The code as the session found it, which ``final_check`` compares with."""

import asyncio
import shutil
import subprocess
import sys
import time

import pytest

from karox6.tools.baseline import Baseline

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def git(ws, *args):
    subprocess.run(["git", *args], cwd=ws, check=True, capture_output=True)


def make_repo(ws):
    (ws / "pkgdir").mkdir()
    (ws / "pkgdir" / "lib.py").write_text("ONE = 1\n")
    git(ws, "init", "-q")
    git(ws, "add", ".")
    git(ws, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")


def test_the_snapshot_keeps_uncommitted_edits_present_at_the_start(ctx):
    """The original is the work tree as the session found it, not HEAD."""
    make_repo(ctx.workspace)
    lib = ctx.workspace / "pkgdir" / "lib.py"
    lib.write_text("ONE = 2\n")  # the user's own edit, before the session
    base = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    lib.write_text("ONE = 3\n")
    tree = base._extract()
    assert (tree / "pkgdir" / "lib.py").read_text().strip() == "ONE = 2"
    assert lib.read_text().strip() == "ONE = 3"  # the work tree is left alone
    base.drop_tree()
    assert not tree.exists()
    assert lib.exists()


def test_imports_come_from_the_snapshot_not_the_work_tree(ctx):
    """A project directory on the interpreter's path (as an editable install puts it there)
    is replaced by the same directory of the snapshot."""
    make_repo(ctx.workspace)
    env = {"PYTHONPATH": str(ctx.workspace / "pkgdir")}
    base = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    python = sys.executable.replace("\\", "/")
    tree, paths = asyncio.run(base._prepare(python, env, time.monotonic() + 60))
    assert str(tree / "pkgdir") in paths
    assert str(ctx.workspace) not in base._pythonpath(paths, env)


def test_no_snapshot_outside_git(ctx):
    assert Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell) is None
