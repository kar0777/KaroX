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
NOTE = "KaroX re-ran these failing tests"

LIB = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"
TESTS = (
    "from lib import add, sub\n\n\n"
    "def test_add():\n    assert add(1, 2) == 3\n\n\n"
    "def test_sub():\n    assert sub(3, 1) == 2\n\n\n"
    "def test_old_bug():\n    assert add(0.1, 0.2) == 0.3\n"  # fails before any change
)
BROKEN = LIB.replace("return a - b", "return b - a")


def git(ws, *args):
    subprocess.run(["git", *args], cwd=ws, check=True, capture_output=True)


def make_repo(ws, lib_dir="", test_dir=""):
    (ws / lib_dir).mkdir(parents=True, exist_ok=True)
    (ws / test_dir).mkdir(parents=True, exist_ok=True)
    (ws / lib_dir / "lib.py").write_text(LIB)
    (ws / test_dir / "test_lib.py").write_text(TESTS)
    git(ws, "init", "-q")
    git(ws, "-c", "user.email=t@t", "-c", "user.name=t", "add", ".")
    git(ws, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base")


def run(ctx, command, **extra):
    return asyncio.run(
        ShellTool(ctx.shell).run({"command": command, "timeout": 120000, **extra}, ctx)
    )


def line(text, label):
    assert f"{label}:" in text, text
    return text.split(f"{label}:")[1].split("\n")[0]


def test_failing_tests_are_split_into_old_and_new(ctx):
    make_repo(ctx.workspace)
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    assert ctx.baseline is not None
    # the agent's change breaks sub; test_old_bug was failing already; it adds a test
    (ctx.workspace / "lib.py").write_text(BROKEN)
    (ctx.workspace / "test_lib.py").write_text(TESTS + "\n\ndef test_new():\n    assert False\n")
    result = run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_lib.py")
    text = result.content
    assert NOTE in text, text
    assert "test_old_bug" in line(text, "failed there too")
    assert "test_sub" not in line(text, "failed there too")
    assert "test_sub" in line(text, "passed there")
    assert "test_new" in line(text, "not found there")
    assert result.meta.get("baseline") is True
    # the work tree is untouched by the snapshot and the check
    assert "return b - a" in (ctx.workspace / "lib.py").read_text()
    # a second run answers from the cache
    logs = len(list((ctx.session_dir / "baseline").glob("run-*.log")))
    again = run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_lib.py")
    assert "test_sub" in line(again.content, "passed there")
    assert len(list((ctx.session_dir / "baseline").glob("run-*.log"))) == logs


def test_imports_come_from_the_snapshot_not_the_work_tree(ctx):
    """Code imported from a project directory on the interpreter's path (as an editable
    install puts it there) must resolve inside the snapshot."""
    make_repo(ctx.workspace, lib_dir="pkgdir", test_dir="tests")
    ctx.env = {"PYTHONPATH": str(ctx.workspace / "pkgdir")}
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    (ctx.workspace / "pkgdir" / "lib.py").write_text(BROKEN)
    result = run(ctx, f"cd tests && {PY} -m pytest -q -p no:cacheprovider test_lib.py")
    assert "test_lib.py::test_sub" in line(result.content, "passed there")
    assert "test_lib.py::test_old_bug" in line(result.content, "failed there too")


def test_silent_without_failures_or_for_own_baselines(ctx):
    make_repo(ctx.workspace)
    (ctx.workspace / "test_lib.py").write_text(TESTS.replace("== 0.3", "== add(0.1, 0.2)"))
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    ok = run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_lib.py")
    assert "passed" in ok.content
    assert NOTE not in ok.content
    (ctx.workspace / "lib.py").write_text(BROKEN)
    own = run(
        ctx, f"git stash -q && {PY} -m pytest -q -p no:cacheprovider test_lib.py; git stash pop -q"
    )
    assert NOTE not in own.content
    assert not (ctx.session_dir / "baseline" / "tree").exists()  # never extracted


def test_snapshot_keeps_uncommitted_edits_present_at_start(ctx):
    """The original is the work tree as the session found it, not HEAD."""
    make_repo(ctx.workspace)
    (ctx.workspace / "lib.py").write_text(BROKEN)  # the user's own edit, before the session
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    result = run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_lib.py")
    assert "test_sub" in line(result.content, "failed there too")


def test_job_output_annotates_a_finished_background_run_once(ctx):
    make_repo(ctx.workspace)
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    (ctx.workspace / "lib.py").write_text(BROKEN)

    async def scenario():
        started = await ShellTool(ctx.shell).run(
            {
                "command": f"{PY} -m pytest -q -p no:cacheprovider test_lib.py",
                "run_in_background": True,
            },
            ctx,
        )
        job_id = started.meta["job_id"]
        out = await JobOutputTool().run({"job_id": job_id, "wait": True, "timeout": 120000}, ctx)
        again = await JobOutputTool().run({"job_id": job_id}, ctx)
        await ctx.jobs.shutdown()
        return out.content, again.content

    text, again = asyncio.run(scenario())
    assert "test_lib.py::test_sub" in line(text, "passed there")
    assert NOTE not in again


def test_no_snapshot_outside_git(ctx):
    assert Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell) is None


def test_filtered_output_still_names_the_failures(ctx):
    """`| tail -2` hides the FAILED lines; the JUnit report pytest wrote still names them,
    and ids relative to a rootdir above the run directory resolve."""
    make_repo(ctx.workspace, test_dir="tests")
    (ctx.workspace / "pytest.ini").write_text("[pytest]\npythonpath = .\n")
    git(ctx.workspace, "add", ".")
    git(ctx.workspace, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "ini")
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    (ctx.workspace / "lib.py").write_text(BROKEN)
    result = run(ctx, f"cd tests && {PY} -m pytest -q -p no:cacheprovider test_lib.py | tail -1")
    assert "FAILED" not in result.content.split(NOTE)[0]
    assert "tests/test_lib.py::test_sub" in line(result.content, "passed there")
    assert "tests/test_lib.py::test_old_bug" in line(result.content, "failed there too")
    assert not list((ctx.session_dir / "baseline").glob("junit-*.xml"))  # read and removed


def test_no_report_when_the_project_disables_junitxml(ctx):
    make_repo(ctx.workspace)
    (ctx.workspace / "pytest.ini").write_text("[pytest]\naddopts = -p no:junitxml\n")
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    (ctx.workspace / "lib.py").write_text(BROKEN)
    result = run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_lib.py")
    assert "unrecognized arguments" not in result.content
    assert "test_sub" in line(result.content, "passed there")  # visible ids still work


def test_inherited_test_method_is_named_by_its_class_not_its_file(ctx):
    """JUnit's `file` names the base class's file for an inherited method; the id must be
    the test module's."""
    make_repo(ctx.workspace, test_dir="tests")
    (ctx.workspace / "tests" / "helpers.py").write_text(
        "from lib import sub\n\n\nclass Mixin:\n    def test_sub(self):\n"
        "        assert sub(3, 1) == 2\n"
    )
    (ctx.workspace / "tests" / "test_lib.py").write_text(
        "from helpers import Mixin\n\n\nclass TestLib(Mixin):\n    pass\n"
    )
    (ctx.workspace / "pytest.ini").write_text("[pytest]\npythonpath = . tests\n")
    git(ctx.workspace, "add", ".")
    git(ctx.workspace, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "mixin")
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    (ctx.workspace / "lib.py").write_text(BROKEN)
    result = run(ctx, f"{PY} -m pytest -q -p no:cacheprovider tests | tail -1")
    assert "tests/test_lib.py::TestLib::test_sub" in line(result.content, "passed there")


def test_no_report_where_the_user_drives_pytest_options(ctx):
    make_repo(ctx.workspace)
    baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    assert baseline is not None
    env: dict[str, str] = {}
    assert baseline.junit_env("pytest -q | tail -1", env) is not None
    assert baseline.junit_env("pytest tests/test_junit_export.py | tail -1", env) is not None
    for command in (
        "pytest --junitxml=out.xml",
        "PYTEST_ADDOPTS='-k smoke' pytest -q",
        "pytest tests/a.py; pytest tests/b.py",
        "pytest -c other.ini",
    ):
        assert baseline.junit_env(command, env) is None, command
    assert baseline.junit_env("pytest", {"PYTEST_ADDOPTS": "--junitxml=x.xml"}) is None
    baseline.cleanup()
    assert not list((ctx.session_dir / "baseline").glob("junit-*.xml"))


UT_TESTS = (
    "import unittest\n\nfrom lib import add, sub\n\n\n"
    "class TestLib(unittest.TestCase):\n"
    "    def test_sub(self):\n        self.assertEqual(sub(3, 1), 2)\n\n"
    "    def test_old_bug(self):\n        self.assertEqual(add(0.1, 0.2), 0.3)\n"
)


def test_unittest_failures_are_split_too(ctx):
    make_repo(ctx.workspace)
    (ctx.workspace / "test_ut.py").write_text(UT_TESTS)
    git(ctx.workspace, "add", ".")
    git(ctx.workspace, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "ut")
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    (ctx.workspace / "lib.py").write_text(BROKEN)
    (ctx.workspace / "test_ut.py").write_text(
        UT_TESTS + "\n    def test_new(self):\n        self.fail('new')\n"
    )
    result = run(ctx, f"{PY} -m unittest test_ut")
    assert "test_ut.TestLib.test_sub" in line(result.content, "passed there")
    assert "test_ut.TestLib.test_old_bug" in line(result.content, "failed there too")
    assert "test_ut.TestLib.test_new" in line(result.content, "not found there")


def test_unittest_discover_ids_import_from_the_start_directory(ctx):
    make_repo(ctx.workspace, test_dir="tests")
    (ctx.workspace / "tests" / "test_ut.py").write_text(UT_TESTS)
    git(ctx.workspace, "add", ".")
    git(ctx.workspace, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "ut")
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    (ctx.workspace / "lib.py").write_text(BROKEN)
    result = run(ctx, f"{PY} -m unittest discover -s tests -p 'test_ut*'")
    assert "test_ut.TestLib.test_sub" in line(result.content, "passed there")
    assert "test_ut.TestLib.test_old_bug" in line(result.content, "failed there too")
