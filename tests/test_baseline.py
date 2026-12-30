"""The code as the session found it, which ``final_check`` compares with."""

import asyncio
import shutil
import subprocess
import sys
import threading
import time

import pytest

from karox6.tools.baseline import Baseline, Stop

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


def test_only_the_listing_of_files_is_ended_early(tmp_path):
    """A killed `git stash create` would leave its lock in the user's repository."""
    code = "import time; time.sleep(1.5); open('done', 'w').close()"

    def stopped_after(name):
        stop = Stop()
        said = []
        command = [sys.executable, "-c", code] if name == "stash" else [sys.executable, "ls-files"]
        if name == "ls-files":  # Python runs the file of that name
            (tmp_path / "ls-files").write_text(code.replace("1.5", "30"), encoding="utf-8")
        work = threading.Thread(target=lambda: said.append(stop.run(command, tmp_path)))
        started = time.monotonic()
        work.start()
        time.sleep(0.4)
        stop.stop()
        work.join(25)
        assert said == [None]
        assert stop.run(command, tmp_path) is None  # and nothing is started after it
        return time.monotonic() - started

    stopped_after("stash")
    assert (tmp_path / "done").exists()
    (tmp_path / "done").unlink()
    assert stopped_after("ls-files") < 25
    assert not (tmp_path / "done").exists()


def test_a_folder_that_became_an_ignored_file_is_not_written_through(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("mine")
    repo = tmp_path / "repo"
    repo.mkdir()
    make_repo(repo)
    (repo / "build").write_text("new")
    (repo / "settings.py").write_text("NEW = 1")  # tracked at the start, ignored since
    (repo / ".gitignore").write_text("build\nsettings.py\n")
    tree = tmp_path / "tree"
    (tree / "build").mkdir(parents=True)
    (tree / "settings.py").write_text("OLD = 1")
    try:
        (tree / "build" / "build").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks need privileges here")
    Baseline(repo, repo, "", tmp_path / "home", None)._copy_ignored(tree)
    assert outside.read_text() == "mine"
    assert (tree / "settings.py").read_text() == "OLD = 1"
