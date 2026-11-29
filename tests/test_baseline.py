"""Baseline check: failing pytest ids re-run on the code as the session found it."""

import asyncio
import shutil
import subprocess
import sys

import pytest

from karox6.tools.baseline import Baseline
from karox6.tools.jobs import JobOutputTool
from karox6.tools.shell import ShellTool

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

PY = sys.executable.replace("\\", "/")

LIB = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"
TESTS = (
    "from lib import add, sub\n\n\n"
    "def test_add():\n    assert add(1, 2) == 3\n\n\n"
    "def test_sub():\n    assert sub(3, 1) == 2\n\n\n"
    "def test_old_bug():\n    assert add(0.1, 0.2) == 0.3\n"  # fails before any change
)


def git(ws, *args):
    subprocess.run(["git", *args], cwd=ws, check=True, capture_output=True)


def make_repo(ws):
    (ws / "lib.py").write_text(LIB)
    (ws / "test_lib.py").write_text(TESTS)
    git(ws, "init", "-q")
    git(ws, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    git(ws, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")


def run(ctx, command, **extra):
    return asyncio.run(
        ShellTool(ctx.shell).run({"command": command, "timeout": 120000, **extra}, ctx)
    )


def test_failing_tests_are_split_into_old_and_new(ctx):
    make_repo(ctx.workspace)
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    assert ctx.baseline is not None
    # the agent's change breaks sub; test_old_bug was failing already; it adds a test
    (ctx.workspace / "lib.py").write_text(LIB.replace("return a - b", "return b - a"))
    (ctx.workspace / "test_lib.py").write_text(TESTS + "\n\ndef test_new():\n    assert False\n")
    result = run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_lib.py")
    text = result.content
    assert "baseline check by KaroX" in text, text
    before = text.split("failing before your changes:")[1].split("\n")[0]
    since = text.split("fail since your changes:")[1].split("\n")[0]
    new = text.split("(new tests):")[1].split("\n")[0]
    assert "test_old_bug" in before
    assert "test_sub" not in before
    assert "test_sub" in since
    assert "test_old_bug" not in since
    assert "test_new" in new
    assert result.meta.get("baseline") is True
    # the work tree is untouched by the snapshot and the check
    assert "return b - a" in (ctx.workspace / "lib.py").read_text()
    # a second run answers from the cache (no new run directory entries needed)
    logs = len(list((ctx.session_dir / "baseline").glob("run-*.log")))
    again = run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_lib.py")
    assert "fail since your changes:" in again.content
    assert len(list((ctx.session_dir / "baseline").glob("run-*.log"))) == logs


def test_silent_without_failures_or_for_own_baselines(ctx):
    make_repo(ctx.workspace)
    (ctx.workspace / "test_lib.py").write_text(TESTS.replace("== 0.3", "== add(0.1, 0.2)"))
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    ok = run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_lib.py")
    assert "passed" in ok.content
    assert "baseline check" not in ok.content
    (ctx.workspace / "lib.py").write_text(LIB.replace("return a - b", "return b - a"))
    own = run(
        ctx, f"git stash -q && {PY} -m pytest -q -p no:cacheprovider test_lib.py; git stash pop -q"
    )
    assert "baseline check" not in own.content
    assert not (ctx.session_dir / "baseline" / "tree").exists()  # never extracted


def test_snapshot_keeps_uncommitted_edits_present_at_start(ctx):
    """The original is the work tree as the session found it, not HEAD."""
    make_repo(ctx.workspace)
    (ctx.workspace / "lib.py").write_text(LIB.replace("return a - b", "return b - a"))  # user's
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    result = run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_lib.py")
    assert "test_sub" in result.content.split("failing before your changes:")[1].split("\n")[0]


def test_job_output_annotates_a_finished_background_run(ctx):
    make_repo(ctx.workspace)
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    (ctx.workspace / "lib.py").write_text(LIB.replace("return a - b", "return b - a"))

    async def scenario():
        started = await ShellTool(ctx.shell).run(
            {
                "command": f"{PY} -m pytest -q -p no:cacheprovider test_lib.py",
                "run_in_background": True,
            },
            ctx,
        )
        out = await JobOutputTool().run(
            {"job_id": started.meta["job_id"], "wait": True, "timeout": 120000}, ctx
        )
        await ctx.jobs.shutdown()
        return out.content

    text = asyncio.run(scenario())
    assert "fail since your changes: test_lib.py::test_sub" in text, text


def test_no_snapshot_outside_git(ctx):
    assert Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell) is None
