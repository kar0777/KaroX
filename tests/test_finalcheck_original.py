"""final_check: the original code the change is compared with."""

import asyncio
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from tests.finalcheck_kit import FIXED, PY, TESTS, check, fix, git, snapshot

from karox6.tools.baseline import Baseline
from karox6.tools.finalcheck import original, report, runner, targets

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def test_a_new_file_that_cannot_load_on_the_original_code(ctx, repo):
    (repo / "lib.py").write_text(FIXED + "\n\ndef mul(a, b):\n    return a * b\n")
    (repo / "tests" / "test_mul.py").write_text(
        "from lib import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
    )
    out = check(ctx, new_tests=["tests/test_mul.py"], related_tests=["tests/test_lib.py"])
    assert "they cannot be loaded or run there (ImportError" in out.content
    assert "[final_check: passed" in out.content
    assert not (ctx.original.tree / "tests" / "test_mul.py").exists()


def test_a_relative_interpreter_is_not_looked_up_in_the_snapshot(ctx, repo):
    """.venv is not part of the snapshot: the new tests "could not be run there"."""
    made = [sys.executable, "-m", "venv", "--without-pip", "--system-site-packages", ".venv"]
    subprocess.run(made, cwd=repo, check=True)
    venv = repo / ".venv"
    site = next(venv.glob("Lib/site-packages"), None) or next(venv.glob("lib/*/site-packages"))
    (site / "outer.pth").write_text(str(Path(pytest.__file__).parents[1]))
    (repo / ".gitignore").write_text("__pycache__/\n.venv/\n")
    fix(repo)
    python = ".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python"
    out = check(
        ctx, python=python, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests"]
    )
    assert "1 fail there, so they show the change" in out.content
    assert "also failed on the original code: tests/test_lib.py::test_old_bug" in out.content


def test_a_failure_with_an_unknown_original_result_is_not_a_pass(ctx):
    (ctx.workspace / "test_x.py").write_text("def test_x():\n    assert 0\n")
    out = check(ctx, related_tests=["test_x.py"])
    assert "original result unknown" in out.content
    assert "[final_check: incomplete" in out.content
    assert out.meta["final_check"] is False


def test_an_absolute_target_means_its_copy_in_the_snapshot(ctx, repo):
    fix(repo)
    target = (repo / "tests" / "test_lib.py").as_posix() + "::test_sub"
    out = check(ctx, new_tests=[target])
    assert "1 fail there, so they show the change" in out.content


def test_a_new_test_skipped_on_the_original_code(ctx, repo):
    (repo / "lib.py").write_text(FIXED + "\nNEW = True\n")
    (repo / "tests" / "test_skip.py").write_text(
        "import lib, pytest\n\n\n@pytest.mark.skipif(not hasattr(lib, 'NEW'), reason='old')\n"
        "def test_new():\n    assert lib.NEW\n"
    )
    out = check(ctx, new_tests=["tests/test_skip.py"])
    assert "skipped there: tests/test_skip.py::test_new" in out.content
    assert "all pass there too" not in out.content


def test_the_snapshot_has_files_left_out_of_archives(ctx, repo):
    (repo / ".gitattributes").write_text("tests export-ignore\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "attributes")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo)
    out = check(ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests"])
    assert "1 fail there" in out.content
    assert "also failed on the original code: tests/test_lib.py::test_old_bug" in out.content


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_the_snapshot_never_writes_through_a_link(ctx, repo):
    outside = ctx.session_dir.parent / "outside"
    outside.mkdir()
    (outside / "test_far.py").write_text("def test_far():\n    pass\n")
    (repo / "tests" / "far").symlink_to(outside)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "link")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    (repo / "tests" / "far" / "test_far.py").write_text("def test_far():\n    assert 1\n")
    check(ctx, new_tests=["tests/far/test_far.py"], related_tests=["tests/test_lib.py"])
    assert (outside / "test_far.py").read_text() == "def test_far():\n    assert 1\n"


def test_a_related_file_that_did_not_import_before(ctx, repo):
    (repo / "tests" / "test_dead.py").write_text(
        "from lib import later\n\n\ndef test_dead():\n    assert later == 2\n"
    )
    snapshot(ctx, repo)
    (repo / "lib.py").write_text(FIXED + "\nlater = 1\n")
    out = check(ctx, related_tests=["tests/test_dead.py"])
    assert "also failed on the original code: tests/test_dead.py::test_dead" in out.content


def test_the_snapshot_forgets_the_compiled_new_test(ctx, repo):
    """Same size and same second: Python would take the byte code of the other version."""
    base = ctx.original
    tree = base._extract()
    test = tree / "tests" / "test_lib.py"
    cache = test.parent / "__pycache__"
    cache.mkdir()
    old = cache / "test_lib.cpython-312-pytest-9.pyc"
    other = cache / "test_library.cpython-312.pyc"
    one = original.OriginalCode(runner.Runner(ctx, [PY], [], repo, 1e12))
    undo = {}
    old.write_bytes(b"x")
    other.write_bytes(b"x")
    fix(repo)
    one.lay_tests(tree, ["tests/test_lib.py"], undo)
    assert not old.exists()
    old.write_bytes(b"x")
    original.put_back(undo)
    assert not old.exists()
    assert other.exists()


def test_an_original_run_that_never_started_shows_nothing(ctx, repo):
    fix(repo, tests=TESTS + "\n\ndef test_idle():\n    assert True\n")
    # an untracked configuration file: pytest finds it on the change only
    (repo / "local.ini").write_text("[pytest]\n")
    text = check(
        ctx,
        new_tests=["tests/test_lib.py::test_idle"],
        related_tests=["tests"],
        pytest_args=["-c", "local.ini"],
    ).content
    assert report.VERIFIED not in text
    assert "cannot be loaded" not in text


def test_an_absolute_path_outside_the_workspace_means_the_snapshot_too(ctx, repo):
    (repo / "pkg").mkdir()
    ctx.workspace = repo / "pkg"
    target = f"{repo.as_posix()}/tests/test_lib.py::test_sub"
    assert targets.from_here(target, repo / "pkg", ctx) == "../tests/test_lib.py::test_sub"


def test_a_snapshot_still_being_written_is_removed_too(ctx, repo, monkeypatch):
    base = ctx.original
    real = Baseline._copy_ignored
    drops = []

    def late(self, tree):
        real(self, tree)
        drops.append(1)
        self.drop_tree()  # the session ended meanwhile

    monkeypatch.setattr(Baseline, "_copy_ignored", late)

    async def go():
        return await base.extract()

    assert asyncio.run(go()) is None
    assert drops
    assert not (ctx.session_dir / "baseline" / "tree").exists()


def test_a_test_that_skips_on_its_own_on_both_sides_is_not_broken(ctx, repo):
    # it runs, and fails, only after another test of the same process set something up
    (repo / "tests" / "test_b.py").write_text(
        "import sys\n\nimport pytest\n\n\ndef test_later():\n"
        "    if not hasattr(sys, 'set_by_a'):\n        pytest.skip('needs a')\n"
        "    assert False\n"
    )
    (repo / "tests" / "test_a.py").write_text(
        "import sys\n\n\ndef test_sets():\n    sys.set_by_a = True\n"
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "order")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo)
    text = check(ctx, related_tests=["tests"]).content
    assert "as on the original code" in text
    assert "fail now" not in text  # nor passed: with the others it may be the change
    assert "[final_check: incomplete" in text


def test_a_new_file_that_fails_without_a_snapshot_place(ctx, repo, monkeypatch):
    async def nowhere(self):
        return None

    monkeypatch.setattr(original.OriginalCode, "place", nowhere)
    (repo / "tests" / "test_new.py").write_text("def test_new():\n    assert False\n")
    text = check(ctx, new_tests=["tests/test_new.py"], related_tests=["tests/test_lib.py"]).content
    assert "New tests on your change: 1 failed" in text
    assert "[final_check: FAILED" in text


def test_a_dropped_snapshot_is_extracted_again(ctx, repo, monkeypatch):
    base = ctx.original
    real = Baseline._copy_ignored
    drops = []

    def late(self, tree):
        real(self, tree)
        if not drops:
            drops.append(1)
            self.drop_tree()

    monkeypatch.setattr(Baseline, "_copy_ignored", late)
    fix(repo)
    args = {"new_tests": ["tests/test_lib.py::test_sub"], "related_tests": ["tests"]}
    check(ctx, **args)
    assert drops
    assert "1 fail there, so they show the change" in check(ctx, **args).content
    assert base.tree is not None


def test_a_snapshot_dropped_before_its_thread_started_is_not_written(ctx, repo):
    base = ctx.original

    async def go():
        first = base.extract()
        base.drop_tree()  # the worker may not have started yet
        return await first

    assert asyncio.run(go()) is None
    assert not (ctx.session_dir / "baseline" / "tree").exists()


def test_an_extraction_after_a_drop_does_not_wait_for_the_dropped_one(ctx, repo, monkeypatch):
    base = ctx.original
    real = Baseline._copy_ignored
    go_on = threading.Event()

    def slow_first(self, tree):
        real(self, tree)
        if tree.name == "tree":
            go_on.wait(20)

    monkeypatch.setattr(Baseline, "_copy_ignored", slow_first)

    async def go():
        first = base.extract()
        await asyncio.sleep(0.2)
        base.drop_tree()
        second = await base.extract()
        go_on.set()
        return await first, second

    first, second = asyncio.run(go())
    assert first is None
    assert second is not None
    assert (second / "lib.py").is_file()
    assert base.tree == second
    assert [p.name for p in second.parent.glob("tree*")] == [second.name]


def test_a_failing_test_in_a_file_that_did_not_parse_before(ctx, repo):
    (repo / "tests" / "test_c.py").write_text("class TestC:\n    def test_a(self:\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "broken")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    (repo / "tests" / "test_c.py").write_text(
        "class TestC:\n    def test_a(self):\n        assert False\n"
    )
    text = check(ctx, new_tests=["tests/test_c.py"]).content
    assert "[final_check: FAILED" in text
