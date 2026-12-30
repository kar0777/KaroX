"""final_check: the last verification of a change in one call."""

import asyncio
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from karox6.core.prompt import BASE_PROMPT, FINAL_CHECK_PROMPT
from karox6.tools import baseline, finalcheck, memuse
from karox6.tools.baseline import Baseline
from karox6.tools.finalcheck import PYTHON_CMD, FinalCheckTool
from karox6.tools.proc import ProcessRun

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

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


@pytest.mark.parametrize("room", [True, False])
def test_a_good_change_passes_in_one_call(ctx, repo, monkeypatch, room):
    monkeypatch.setattr(finalcheck, "_room", lambda: room)
    fix(repo)
    out = check(ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests"])
    text = out.content
    assert "New tests on your change: 1 passed" in text
    assert "1 fail there, so they show the change" in text
    assert "tests/test_lib.py::test_sub" in text
    assert "All tests on your change: 1 failed, 2 passed" in text
    assert "also failed on the original code: tests/test_lib.py::test_old_bug" in text
    assert " M lib.py" in text
    assert "[final_check: passed" in text
    assert "Output of" not in text  # old failures need no output
    # the work tree is as the model left it, the snapshot as the session found it
    assert (repo / "lib.py").read_text() == FIXED
    assert (ctx.original.tree / "tests" / "test_lib.py").read_text() == TESTS


def test_new_tests_that_fail(ctx, repo):
    fix(repo, lib=LIB)
    out = check(ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests"])
    assert "New tests on your change: 1 failed" in out.content
    assert "assert -2 == 2" in out.content
    assert "[final_check: FAILED" in out.content
    assert "on the original code: tests/test_lib.py::test_old_bug" in out.content
    assert out.content.count("Output of the") == 1


def test_a_regression_is_told_from_an_old_failure(ctx, repo):
    fix(repo, lib=FIXED.replace("return a + b", "return a + b + 1"))
    out = check(ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests"])
    text = out.content
    assert "your change probably broke them: tests/test_lib.py::test_add" in text
    assert "also failed on the original code: tests/test_lib.py::test_old_bug" in text
    assert "[final_check: FAILED" in text
    assert "Output of the tests on your change" in text


def test_a_new_test_that_passes_without_the_change_is_named(ctx, repo):
    weak = "\n\ndef test_weak():\n    assert add(2, 2) == 4\n"
    fix(repo, tests=TESTS.partition("\n\n\ndef test_old")[0] + NEW + weak)
    out = check(ctx, new_tests=["tests/test_lib.py"])
    assert "1 fail there" in out.content
    assert "added or changed, but pass there too: tests/test_lib.py::test_weak" in out.content
    assert "test_add" not in out.content  # it was there before


def test_only_weak_new_tests(ctx, repo):
    fix(repo, tests=TESTS + "\n\ndef test_weak():\n    assert add(2, 2) == 4\n")
    out = check(ctx, new_tests=["tests/test_lib.py::test_weak"])
    assert "all pass there too, so none of them shows the change" in out.content


def test_a_new_file_that_cannot_load_on_the_original_code(ctx, repo):
    (repo / "lib.py").write_text(FIXED + "\n\ndef mul(a, b):\n    return a * b\n")
    (repo / "tests" / "test_mul.py").write_text(
        "from lib import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
    )
    out = check(ctx, new_tests=["tests/test_mul.py"], related_tests=["tests/test_lib.py"])
    assert "they cannot be loaded or run there (ImportError" in out.content
    assert "[final_check: passed" in out.content
    assert not (ctx.original.tree / "tests" / "test_mul.py").exists()


def test_a_failure_from_running_together_is_not_a_regression(ctx, repo, monkeypatch):
    """Two runs at once can disturb each other: a failure is confirmed alone first."""
    flag = ctx.session_dir / "ran"
    ctx.session_dir.mkdir(parents=True, exist_ok=True)
    flaky = (
        f"\n\ndef test_first_time():\n    import pathlib\n    p = pathlib.Path({str(flag)!r})\n"
        "    old = p.exists()\n    p.write_text('x')\n    assert old\n"
    )
    (repo / "tests" / "test_lib.py").write_text(TESTS + flaky)
    git(repo, "commit", "-qam", "flaky")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    out = check(ctx, related_tests=["tests"])
    assert "passed when run again on their own" in out.content
    assert "[final_check: passed" in out.content


def test_without_a_repository(ctx):
    (ctx.workspace / "test_x.py").write_text("def test_x():\n    pass\n")
    out = check(ctx, new_tests=["test_x.py"], related_tests=["test_x.py"])
    assert "not run (no snapshot of the original code)" in out.content
    assert "All tests on your change: 1 passed" in out.content


def test_the_time_limit_stops_the_run(ctx, repo, monkeypatch):
    (repo / "tests" / "test_slow.py").write_text(
        "import time\n\n\ndef test_slow():\n    time.sleep(60)\n"
    )
    out = check(ctx, related_tests=["tests/test_slow.py"], timeout=10)
    assert "stopped at the time limit" in out.content
    assert "[final_check: FAILED" in out.content


def test_too_much_memory_side_by_side_runs_in_turn(ctx, repo, monkeypatch):
    monkeypatch.setattr(finalcheck, "_room", lambda: True)
    monkeypatch.setattr(finalcheck, "SAMPLE_S", 0.05)
    monkeypatch.setattr(finalcheck, "tree_rss_mb", lambda _pid: 1000)
    fix(repo)
    out = check(ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests"])
    assert "1 fail there, so they show the change" in out.content
    assert "[final_check: passed" in out.content


def test_room_needs_cores_and_free_memory(monkeypatch):
    monkeypatch.setattr(finalcheck.os, "cpu_count", lambda: 4)
    for free, room in ((8000, True), (1000, False), (None, False)):
        monkeypatch.setattr(finalcheck, "available_mb", lambda free=free: free)
        assert finalcheck._room() is room
    monkeypatch.setattr(finalcheck.os, "cpu_count", lambda: 2)
    monkeypatch.setattr(finalcheck, "available_mb", lambda: 8000)
    assert not finalcheck._room()


@pytest.mark.parametrize(
    ("new", "related", "want"),
    [
        (["tests/test_a.py::t"], ["tests"], ["tests"]),
        # pytest finds this file only when it is named
        (["tests/a.py::t"], ["tests"], ["tests/a.py::t", "tests"]),
        (["tests/a.py::t"], ["tests/a.py"], ["tests/a.py"]),
        (["tests/a.py"], ["tests/a.py::t", "tests/b.py"], ["tests/a.py", "tests/b.py"]),
        (["tests/a.py::t"], ["tests/a.py::tt"], ["tests/a.py::t", "tests/a.py::tt"]),
        (["a.py::T::t"], ["./a.py::T"], ["./a.py::T"]),
        (["a.py"], ["a.py", "./a.py"], ["a.py"]),
        (["t/test_a.py"], ["."], ["."]),
        (["x/a.py"], ["y"], ["x/a.py", "y"]),
    ],
)
def test_no_test_is_named_twice(tmp_path, new, related, want):
    assert finalcheck._merged(new, related, tmp_path) == want


def test_all_tests_on_the_change_share_one_run(ctx, repo, monkeypatch):
    real, seen = finalcheck._Check._pytest, []

    async def spy(self, targets, cwd, *args, **kwargs):
        seen.append((list(targets), cwd == self.cwd))
        return await real(self, targets, cwd, *args, **kwargs)

    monkeypatch.setattr(finalcheck._Check, "_pytest", spy)
    fix(repo, tests=TESTS.partition("\n\n\ndef test_old")[0] + NEW)
    out = check(ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests"])
    assert "[final_check: passed" in out.content
    assert sorted(seen, key=str) == [(["tests"], True), (["tests/test_lib.py::test_sub"], False)]


def test_new_tests_a_wider_target_leaves_out(ctx, repo):
    """pytest collects tests/check_*.py only when the file is named."""
    (repo / "lib.py").write_text(FIXED)
    (repo / "tests" / "check_sub.py").write_text(NEW.lstrip())
    out = check(ctx, new_tests=["tests/check_sub.py"], related_tests=["tests"])
    assert "New tests on your change: 1 passed" in out.content
    assert "1 fail there" in out.content


@pytest.mark.parametrize(
    ("command", "fine"),
    [
        ("python", True),
        ("python3.12", True),
        (".venv/bin/python", True),
        ("D:/x/.venv/Scripts/python.exe", True),
        ("uv run python", True),
        ("uv run --group test python", True),
        ("rm -rf / ; python", False),
        ("rm -rf x python", False),
        ("python -c 'x'", False),
        ("$(x) python", False),
        ("uv run rm", False),
        ("uv run rm -rf x python", False),
        ("uv run sh evil.sh python", False),
        ("uv run -q rm python", False),
        ("uv run --extra dev -q python", True),
        ("conda run -n env python", True),
    ],
)
def test_python_names_an_interpreter_only(command, fine):
    assert bool(PYTHON_CMD.fullmatch(command)) is fine


def test_bad_arguments(ctx):
    assert check(ctx).is_error
    assert check(ctx, new_tests=["t.py"], python="rm -rf x").is_error
    assert check(ctx, new_tests=["t.py"], workdir="nowhere").is_error


@pytest.mark.skipif(sys.platform not in ("linux", "win32"), reason="measured there only")
def test_memory_of_a_process_tree():
    code = "x = bytearray(80_000_000); print('up', flush=True); input()"
    kwargs = {} if sys.platform == "win32" else {"start_new_session": True}
    with subprocess.Popen(
        [sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, **kwargs
    ) as child:
        child.stdout.readline()
        used = memuse.tree_rss_mb(child.pid)
        child.communicate(b"\n")
    assert used is not None
    assert 70 <= used <= 400
    free = memuse.available_mb()
    assert free is not None
    assert free > 0


def test_the_prompt_names_the_tool_only_with_the_flag():
    assert "final_check" not in BASE_PROMPT
    assert FINAL_CHECK_PROMPT.count("final_check") == 1
    assert "broader related tests" not in FINAL_CHECK_PROMPT


# -- found in review -------------------------------------------------------------------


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


def test_a_launcher_is_asked_for_its_interpreter_once(ctx, repo, monkeypatch):
    """`uv run` in the snapshot would build an environment for it."""
    real, seen = finalcheck.ProcessRun.start, []

    async def start(argv, **kwargs):
        seen.append((Path(argv[0]).stem, Path(kwargs["cwd"])))
        if argv[0] == "uv":
            argv = [sys.executable, *argv[3:]]
        return await real(argv, **kwargs)

    monkeypatch.setattr(finalcheck.ProcessRun, "start", start)
    monkeypatch.setattr(finalcheck.shutil, "which", lambda name, path=None: None)
    fix(repo)
    out = check(ctx, python="uv run python", new_tests=["tests/test_lib.py::test_sub"])
    assert "1 fail there" in out.content
    assert {cwd for name, cwd in seen if name == "uv"} == {repo}


def test_a_failure_with_an_unknown_original_result_is_not_a_pass(ctx):
    (ctx.workspace / "test_x.py").write_text("def test_x():\n    assert 0\n")
    out = check(ctx, related_tests=["test_x.py"])
    assert "original result unknown" in out.content
    assert "[final_check: incomplete" in out.content
    assert out.meta["final_check"] is False


def test_a_failing_test_the_change_added_fails_the_check(ctx, repo):
    fix(repo, tests=TESTS + "\n\ndef test_wrong():\n    assert add(1, 1) == 3\n")
    out = check(ctx, related_tests=["tests"])
    assert "fail now: tests/test_lib.py::test_wrong" in out.content
    assert "[final_check: FAILED" in out.content


def test_changed_code_in_a_testing_package_is_not_laid_over_the_original(ctx, repo):
    (repo / "pkg" / "testing").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("")
    (repo / "pkg" / "testing" / "__init__.py").write_text("ONE = 0\n")
    (repo / "tests" / "helper.py").write_text("WANT = 0\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "pkg")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    (repo / "pkg" / "testing" / "__init__.py").write_text("ONE = 1\n")
    (repo / "tests" / "helper.py").write_text("WANT = 1\n")
    (repo / "tests" / "test_one.py").write_text(
        "from helper import WANT\nfrom pkg.testing import ONE\n\n\n"
        "def test_one():\n    assert (ONE, WANT) == (1, 1)\n"
    )
    out = check(ctx, new_tests=["tests/test_one.py"])
    assert "1 fail there" in out.content
    assert "(0, 1) == (1, 1)" not in out.content  # the caught failure needs no output


@pytest.mark.parametrize(
    ("path", "test", "own"),
    [
        ("tests/data/x.json", "tests/unit/test_a.py", True),
        ("django/test/client.py", "tests/test_client/tests.py", False),
        ("numpy/testing/utils.py", "numpy/testing/tests/test_utils.py", False),
        ("pkg/test_helpers.py", "tests/test_a.py", False),
        ("conftest.py", "tests/test_a.py", True),
        ("test_b.py", "test_a.py", True),
        ("lib.py", "test_a.py", False),
        ("tests/x.py", "tests", True),
        ("pkg/testing/utils.py", "pkg/testing/test_utils.py", False),
        ("test/data.json", "test/test_a.py", True),
    ],
)
def test_what_belongs_to_the_tests(path, test, own):
    assert finalcheck._belongs(Path(path), Path(test)) is own


def test_an_absolute_target_means_its_copy_in_the_snapshot(ctx, repo):
    fix(repo)
    target = (repo / "tests" / "test_lib.py").as_posix() + "::test_sub"
    out = check(ctx, new_tests=[target])
    assert "1 fail there, so they show the change" in out.content


def test_new_tests_that_load_there_and_new_tests_that_do_not(ctx, repo):
    (repo / "lib.py").write_text(FIXED + "\n\ndef mul(a, b):\n    return a * b\n")
    (repo / "tests" / "test_mul.py").write_text(
        "from lib import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
    )
    for target in ("tests/test_mul.py", "tests/test_mul.py::test_mul"):
        out = check(ctx, new_tests=["tests/test_lib.py::test_add", target])
        assert "1 cannot be loaded or run there (ImportError" in out.content
        assert "all pass there too" not in out.content


def test_a_new_test_skipped_on_the_original_code(ctx, repo):
    (repo / "lib.py").write_text(FIXED + "\nNEW = True\n")
    (repo / "tests" / "test_skip.py").write_text(
        "import lib, pytest\n\n\n@pytest.mark.skipif(not hasattr(lib, 'NEW'), reason='old')\n"
        "def test_new():\n    assert lib.NEW\n"
    )
    out = check(ctx, new_tests=["tests/test_skip.py"])
    assert "skipped there: tests/test_skip.py::test_new" in out.content
    assert "all pass there too" not in out.content


@pytest.mark.parametrize("stop", [["-x"], ["-xq"], ["--maxfail=1"], ["--maxfail", "1"]])
def test_every_broken_test_is_named_even_with_stop_options(ctx, repo, stop):
    two = "\n\ndef test_two():\n    assert add(2, 2) == 4\n"
    (repo / "tests" / "test_lib.py").write_text(TESTS + two)
    git(repo, "commit", "-qam", "two")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    (repo / "lib.py").write_text(LIB.replace("a + b", "a + b + 1"))
    out = check(ctx, related_tests=["tests"], pytest_args=stop)
    line = next(row for row in out.content.splitlines() if "your change probably broke them" in row)
    assert "test_add" in line
    assert "test_two" in line


def test_parameters_with_spaces_and_strict_xfail(ctx, repo):
    more = (
        "import pytest\nfrom lib import sub\n\n\n"
        "@pytest.mark.parametrize('w', ['a b', \"it's, @x\"])\n"
        "def test_word(w):\n    assert sub(1, 1) == 0\n\n\n"
        "@pytest.mark.xfail(strict=True)\n"
        "def test_known():\n    assert sub(3, 1) == 2\n"
    )
    (repo / "tests" / "test_more.py").write_text(more)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "more")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    (repo / "lib.py").write_text(LIB.replace("b - a", "a - b if a - b else 9"))
    out = check(ctx, related_tests=["tests/test_more.py"], pytest_args=["-rN"])
    broke = next(row for row in out.content.splitlines() if "probably broke them" in row)
    assert "test_word[a b]" in broke
    assert "test_word[it's, @x]" in broke
    assert "expected to fail there), fail now: tests/test_more.py::test_known" in out.content


def test_a_configuration_file_below_the_run_directory(ctx, repo):
    """pytest takes its directory as the rootdir: ids start there."""
    (repo / "sub" / "checks").mkdir(parents=True)
    (repo / "sub" / "pytest.ini").write_text("[pytest]\naddopts = --junit-prefix=x\n")
    (repo / "sub" / "checks" / "test_s.py").write_text("def test_s():\n    assert 0\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "sub")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    out = check(ctx, related_tests=["sub/checks"])
    assert "also failed on the original code: sub/checks/test_s.py::test_s" in out.content
    assert "[final_check: passed" in out.content


def test_a_test_file_the_change_broke(ctx, repo):
    (repo / "lib.py").write_text(FIXED.replace("def add", "def plus"))
    out = check(ctx, related_tests=["tests"])
    assert "your change probably broke them: tests/test_lib.py" in out.content
    assert "[final_check: FAILED" in out.content


def test_a_cancel_while_the_tests_are_laid_restores_the_snapshot(ctx, repo, monkeypatch):
    fix(repo)
    lay = finalcheck._Check._lay_tests

    def slow(self, *args):
        lay(self, *args)
        import time

        time.sleep(0.6)

    monkeypatch.setattr(finalcheck._Check, "_lay_tests", slow)

    async def go():
        task = asyncio.ensure_future(
            FinalCheckTool().run({"new_tests": ["tests/test_lib.py::test_sub"], "python": PY}, ctx)
        )
        laid = None
        while laid is None or "test_sub" not in laid:
            await asyncio.sleep(0.02)
            tree = ctx.original.tree
            file = tree / "tests" / "test_lib.py" if tree else None
            laid = file.read_text() if file and file.is_file() else None
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()  # impatience must not stop the clean-up
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert (ctx.original.tree / "tests" / "test_lib.py").read_text() == TESTS


def test_a_run_going_on_alone_is_not_stopped_for_memory(ctx, repo, monkeypatch):
    monkeypatch.setattr(finalcheck, "_room", lambda: True)
    monkeypatch.setattr(finalcheck, "SAMPLE_S", 0.05)
    monkeypatch.setattr(finalcheck, "tree_rss_mb", lambda _pid: 1000)
    monkeypatch.setattr(finalcheck.ProcessRun, "active", property(lambda self: False))
    fix(repo)
    out = check(ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests"])
    assert "1 fail there" in out.content
    assert "[final_check: passed" in out.content


def test_the_memory_limit_of_the_own_group(tmp_path):
    files = memuse._cgroup_files(tmp_path, "0::/a/b\n4:memory:/docker/x\n3:cpu:/y\n")
    names = [limit.relative_to(tmp_path).as_posix() for limit, _used in files]
    assert names == [
        "a/b/memory.max",
        "a/memory.max",
        "memory.max",
        "memory/docker/x/memory.limit_in_bytes",
        "memory/docker/memory.limit_in_bytes",
        "memory/memory.limit_in_bytes",
    ]


def test_a_snapshot_when_only_file_times_changed(ctx, repo, monkeypatch):
    """`git stash create` refuses in a fresh container until the index is refreshed."""
    real, calls = baseline._git, []

    def git_(root, *args, **kwargs):
        calls.append(args[0])
        done = real(root, *args, **kwargs)
        if args[0] == "stash" and "status" not in calls:
            done.returncode = 1
        return done

    monkeypatch.setattr(baseline, "_git", git_)
    assert Baseline.snapshot(repo, ctx.session_dir, ctx.shell) is not None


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


# -- found in the second review -------------------------------------------------------


def snapshot(ctx, repo, message="more"):
    git(repo, "add", ".")
    git(repo, "commit", "-qm", message)
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)


@pytest.mark.parametrize(
    ("given", "want"),
    [
        (["-c", "pytest.ini"], ["-c", "pytest.ini"]),
        (["-k", "pytest", "-Wignore"], ["-Wignore"]),
        (["-W", "error", "-m", "not slow", "-rN", "-n4"], ["-W", "error"]),
        (["--reactor", "none", "--tb=short", "-o", "x=y"], ["--reactor", "none", "-o", "x=y"]),
    ],
)
def test_options_kept_for_named_tests(given, want):
    assert finalcheck._plain_options(given) == want


def test_runs_with_different_root_directories_are_compared_by_path(ctx, repo):
    """sub/pytest.ini moves pytest's rootdir only when every target is below sub."""
    (repo / "sub" / "checks").mkdir(parents=True)
    (repo / "sub" / "pytest.ini").write_text("[pytest]\n")
    (repo / "sub" / "checks" / "test_s.py").write_text("def test_s():\n    assert 0\n")
    snapshot(ctx, repo)
    (repo / "lib.py").write_text(FIXED)
    (repo / "sub" / "checks" / "test_n.py").write_text(
        "import pathlib, sys\n\nsys.path.insert(0, str(pathlib.Path(__file__).parents[2]))\n"
        + NEW.lstrip()
    )
    out = check(
        ctx, new_tests=["sub/checks/test_n.py::test_sub"], related_tests=["sub/checks", "tests"]
    )
    assert "1 fail there, so they show the change" in out.content
    old = next(row for row in out.content.splitlines() if "also failed on the original" in row)
    assert "sub/checks/test_s.py::test_s" in old
    assert "tests/test_lib.py::test_old_bug" in old
    assert "[final_check: passed" in out.content


@pytest.mark.parametrize("others", [["tests/test_lib.py::test_sub"], []])
def test_every_new_test_runs_even_if_a_wider_target_leaves_it_out(ctx, repo, others):
    fix(repo)
    if not others:
        (repo / "tests" / "test_lib.py").unlink()
    (repo / "tests" / "check_sub.py").write_text("def test_c():\n    assert 0\n")
    out = check(ctx, new_tests=[*others, "tests/check_sub.py"], related_tests=["tests"])
    assert "1 failed" in out.content.splitlines()[0]
    assert "[final_check: FAILED" in out.content


def test_pytest_failing_without_a_failing_test_is_no_pass(ctx, repo):
    conftest = repo / "tests" / "conftest.py"
    conftest.write_text(
        conftest.read_text()
        + "\n\ndef pytest_sessionfinish(session):\n    session.exitstatus = 1\n"
    )
    out = check(ctx, related_tests=["tests/test_lib.py::test_add"])
    assert "not because of a failing test" in out.content
    assert "[final_check: FAILED" in out.content


def test_targets_above_the_run_directory(ctx, repo):
    """pytest names a missing id by its absolute path."""
    (repo / "work").mkdir()
    (repo / "work" / "x.txt").write_text("")
    snapshot(ctx, repo)
    fix(repo, tests=TESTS + "\n\ndef test_wrong():\n    assert add(1, 1) == 3\n")
    out = check(ctx, workdir="work", related_tests=["../tests"])
    assert "fail now: tests/test_lib.py::test_wrong" in out.content
    assert "also failed on the original code: tests/test_lib.py::test_old_bug" in out.content


def test_a_target_with_dots_in_an_absolute_path(ctx, repo):
    fix(repo)
    target = (repo / "tests").as_posix() + "/../tests/test_lib.py::test_sub"
    assert "1 fail there" in check(ctx, new_tests=[target]).content


def test_an_interpreter_below_the_run_directory(ctx, repo):
    place = repo / "back" / "bin"
    place.mkdir(parents=True)
    (place / "python").write_text("")
    got = finalcheck._interpreter("bin/python", ctx, repo / "back")
    assert got == [str(place / "python")]


def test_a_related_file_that_did_not_import_before(ctx, repo):
    (repo / "tests" / "test_dead.py").write_text(
        "from lib import later\n\n\ndef test_dead():\n    assert later == 2\n"
    )
    snapshot(ctx, repo)
    (repo / "lib.py").write_text(FIXED + "\nlater = 1\n")
    out = check(ctx, related_tests=["tests/test_dead.py"])
    assert "also failed on the original code: tests/test_dead.py::test_dead" in out.content


# -- the time limit --------------------------------------------------------------------


@pytest.mark.parametrize("broken", [False, True])
def test_what_ran_until_the_time_limit_counts(ctx, repo, monkeypatch, broken):
    fix(repo, lib=FIXED.replace("a + b", "a + b + 1") if broken else FIXED)
    (repo / "tests" / "test_slow.py").write_text(
        "import time\n\n\ndef test_slow():\n    time.sleep(120)\n"
    )
    out = check(
        ctx,
        new_tests=["tests/test_lib.py::test_sub"],
        related_tests=["tests/test_lib.py", "tests/test_slow.py"],
        timeout=10,
    )
    text = out.content
    assert "New tests on your change: 1 passed" in text
    assert "1 fail there, so they show the change" in text
    assert "stopped at the time limit: the tests after that did not run" in text
    assert "also failed on the original code: tests/test_lib.py::test_old_bug" in text
    if broken:
        assert "your change probably broke them: tests/test_lib.py::test_add" in text
        assert "[final_check: FAILED" in text
    else:
        assert "[final_check: passed as far as it ran" in text


def test_new_tests_after_the_time_limit_still_run(ctx, repo):
    fix(repo)
    (repo / "tests" / "test_a_slow.py").write_text(
        "import time\n\n\ndef test_quick():\n    pass\n\n\ndef test_slow():\n    time.sleep(120)\n"
    )
    out = check(ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests"], timeout=10)
    assert "New tests on your change: 1 passed" in out.content
    assert "[final_check: passed as far as it ran" in out.content


def test_a_test_interrupted_midway_has_no_result(tmp_path):
    report = tmp_path / "r.xml"
    report.write_text(
        '<testsuites><testsuite><testcase classname="a" name="t" time="1"/>'
        '<testcase time="0.0"/></testsuite></testsuites>'
    )
    assert finalcheck.read_cases(report) == {("a", "t"): "ok"}


def test_a_wrong_path_or_name_does_not_stop_the_check(ctx, repo):
    fix(repo)
    out = check(
        ctx,
        new_tests=["tests/test_lib.py::test_sub"],
        related_tests=["tests/test_nowhere.py", "tests/test_lib.py::TestNo", "tests/test_lib.py"],
    )
    assert "left out of related_tests: tests/test_nowhere.py" in out.content
    assert "1 fail there, so they show the change" in out.content
    assert "All tests on your change: 1 failed, 2 passed" in out.content
    assert "[final_check: passed" in out.content


def test_a_wrong_name_among_related_tests(ctx, repo):
    out = check(ctx, related_tests=["tests/test_lib.py::test_no", "tests/test_lib.py::test_add"])
    assert "No such test, left out: tests/test_lib.py::test_no" in out.content
    assert "[final_check: passed" in out.content


@pytest.mark.parametrize("target", ["tests/test_new.py", "tests/test_lib.py::test_no"])
def test_a_new_test_that_does_not_exist_is_a_failure(ctx, repo, target):
    fix(repo)
    out = check(ctx, new_tests=[target], related_tests=["tests/test_lib.py::test_add"])
    assert "left out" in out.content
    assert "[final_check: FAILED" in out.content


def test_a_named_test_whose_file_does_not_import_has_failed(ctx, repo):
    (repo / "lib.py").write_text(LIB.replace("def add", "def plus"))
    out = check(
        ctx, related_tests=["tests/test_lib.py::test_add", "tests/test_lib.py::test_old_bug"]
    )
    assert "your change probably broke them: tests/test_lib.py" in out.content
    assert "exit code" not in out.content


def test_a_changed_test_file_without_tests(ctx, repo):
    fix(repo)
    (repo / "tests" / "test_base.py").write_text("class Base:\n    pass\n")
    out = check(
        ctx,
        new_tests=["tests/test_base.py", "tests/test_lib.py::test_sub"],
        related_tests=["tests"],
    )
    assert "No tests in: tests/test_base.py" in out.content
    assert "[final_check: passed" in out.content


def test_import_paths_of_an_editable_namespace_package(tmp_path):
    """`kfp.kubernetes` put .../kfp on the path: `import kubernetes` found the wrong one."""
    root = tmp_path / "platform" / "kfp" / "kubernetes"
    top = tmp_path / "sdk" / "kfp"
    (tmp_path / "__editable___x_finder.py").write_text(
        f"MAPPING: dict[str, str] = {{'kfp.kubernetes': {str(root)!r}, 'kfp': {str(top)!r}}}\n"
    )
    script = (
        f"import site\nsite.getsitepackages = lambda: [{str(tmp_path)!r}]\n" + baseline.IMPORT_PATHS
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    rows = done.stdout.splitlines()
    assert str(tmp_path / "platform") in rows
    assert str(tmp_path / "sdk") in rows
    assert str(root.parent) not in rows


@pytest.mark.parametrize(
    ("args", "tests", "said"),
    [
        ({"new_tests": ["tests/test_lib.py::test_sub"], "related_tests": ["tests"]}, NEW, True),
        # no new test, no other test, a new test that shows nothing: no such claim
        ({"related_tests": ["tests"]}, NEW, False),
        ({"new_tests": ["tests/test_lib.py::test_sub"]}, NEW, False),
        (
            {"new_tests": ["tests/test_lib.py::test_idle"], "related_tests": ["tests"]},
            "\n\ndef test_idle():\n    assert True\n",
            False,
        ),
    ],
)
def test_the_change_is_called_verified_only_when_it_is(ctx, repo, args, tests, said):
    fix(repo, tests=TESTS + tests)
    text = check(ctx, **args).content
    assert "[final_check: passed" in text
    assert (finalcheck.VERIFIED in text) is said


def test_a_failed_check_is_never_called_verified(ctx, repo):
    new = {"new_tests": ["tests/test_lib.py::test_sub"], "related_tests": ["tests"]}
    fix(repo, lib=FIXED + "\n\nadd = None\n")
    text = check(ctx, **new).content
    assert "[final_check: FAILED" in text
    assert finalcheck.VERIFIED not in text


# -- third review: verdicts that claimed too much or too little ----------------------


def test_a_file_that_loads_only_alone_is_judged_by_its_tests(ctx, repo):
    # two test files of one name without __init__.py: together the second does not load
    for d in ("a", "b"):
        (repo / d).mkdir()
    (repo / "a" / "test_same.py").write_text("def test_a():\n    assert True\n")
    (repo / "b" / "test_same.py").write_text(
        "import pathlib, sys\nsys.path.insert(0, str(pathlib.Path(__file__).parents[1]))\n"
        "from lib import add\n\n\ndef test_reg():\n    assert add(1, 2) == 3\n"
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "two")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    assert "[final_check: passed" in check(ctx, related_tests=["a", "b"]).content
    (repo / "lib.py").write_text(FIXED.replace("a + b", "a + b + 1"))
    text = check(ctx, related_tests=["a", "b"]).content
    assert "[final_check: FAILED" in text
    assert "b/test_same.py::test_reg" in text


@pytest.mark.parametrize("where", ["ini", "env"])
def test_a_project_that_stops_at_the_first_failure_is_run_to_the_end(ctx, repo, monkeypatch, where):
    if where == "ini":
        (repo / "pytest.ini").write_text("[pytest]\naddopts = -x\n")
    else:
        ctx.env = {**ctx.env, "PYTEST_ADDOPTS": "--maxfail=1"}
    late = "\n\ndef test_zz_late():\n    from lib import sub\n\n    assert sub(1, 3) == 2\n"
    (repo / "tests" / "test_lib.py").write_text(TESTS + late)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "late")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo, tests=TESTS + late)
    text = check(ctx, related_tests=["tests"]).content
    assert "test_zz_late" in text
    assert "[final_check: FAILED" in text


def test_the_snapshot_forgets_the_compiled_new_test(ctx, repo):
    """Same size and same second: Python would take the byte code of the other version."""
    base = ctx.original
    tree = base._extract()
    test = tree / "tests" / "test_lib.py"
    cache = test.parent / "__pycache__"
    cache.mkdir()
    old = cache / "test_lib.cpython-312-pytest-9.pyc"
    other = cache / "test_library.cpython-312.pyc"
    one = finalcheck._Check(ctx, [PY], [], repo, 1e12)
    undo = {}
    old.write_bytes(b"x")
    other.write_bytes(b"x")
    fix(repo)
    one._lay_tests(base, tree, ["tests/test_lib.py"], undo)
    assert not old.exists()
    old.write_bytes(b"x")
    finalcheck._put_back(undo)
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
    assert finalcheck.VERIFIED not in text
    assert "cannot be loaded" not in text


def test_new_tests_cut_by_the_time_limit_are_said_to_be_cut(ctx, repo, monkeypatch):
    fix(repo)
    (repo / "tests" / "check_slow.py").write_text(
        "import time\n\n\ndef test_fast():\n    from lib import sub\n\n"
        "    assert sub(3, 1) == 2\n\n\ndef test_slow():\n    time.sleep(60)\n"
    )
    monkeypatch.setattr(finalcheck, "GRACE_S", 3)
    text = check(
        ctx, new_tests=["tests/check_slow.py"], related_tests=["tests"], timeout=12
    ).content
    assert "[final_check: passed," not in text
    assert "time limit" in text
    assert finalcheck.VERIFIED not in text


def test_an_old_failure_in_the_file_of_the_new_test_is_old(ctx, repo):
    fix(repo)
    text = check(ctx, new_tests=["tests/test_lib.py"], related_tests=["tests"]).content
    assert "also failed on the original code: tests/test_lib.py::test_old_bug" in text
    assert "[final_check: passed" in text


def test_a_named_test_that_fails_is_never_an_old_failure(ctx, repo):
    fix(repo)
    text = check(
        ctx, new_tests=["tests/test_lib.py::test_old_bug"], related_tests=["tests"]
    ).content
    assert "[final_check: FAILED" in text


@pytest.mark.parametrize(
    "args",
    [
        {"new_tests": ["tests/test_lib.py::test_sub", "tests/test_lib.py::test_typo"]},
        {
            "new_tests": ["tests/test_lib.py::test_sub"],
            "related_tests": ["tests/test_lib.py::test_typo"],
        },
    ],
)
def test_a_test_name_that_matches_nothing_is_not_passed_over(ctx, repo, args):
    fix(repo)
    text = check(ctx, **args).content
    assert text.count("No such test, left out") == 1
    assert "[final_check: FAILED" in text


def test_many_tests_of_a_file_that_does_not_load_take_two_runs(ctx, repo, monkeypatch):
    many = "".join(f"\n\ndef test_n{i}():\n    assert twice(1) == 3\n" for i in range(12))
    (repo / "tests" / "test_twice.py").write_text("from lib import twice\n" + many)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "broken")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo, lib=FIXED + "\n\ndef twice(a):\n    return 2 * a\n")
    runs = []
    real = finalcheck._Check._pytest

    async def counted(self, targets, *a, **k):
        runs.append(len(targets))
        return await real(self, targets, *a, **k)

    monkeypatch.setattr(finalcheck._Check, "_pytest", counted)
    text = check(ctx, related_tests=["tests/test_twice.py"]).content
    assert "also failed on the original code" in text
    assert len(runs) <= 3


def test_without_room_a_slow_check_still_compares_the_new_test(ctx, repo, monkeypatch):
    monkeypatch.setattr(finalcheck, "_room", lambda: False)
    monkeypatch.setattr(finalcheck, "GRACE_S", 3)
    fix(repo)
    (repo / "tests" / "test_zslow.py").write_text(
        "import time\n\n\ndef test_slow():\n    time.sleep(60)\n"
    )
    text = check(
        ctx,
        new_tests=["tests/test_lib.py::test_sub"],
        related_tests=["tests/test_lib.py", "tests/test_zslow.py"],
        timeout=12,
    ).content
    assert "no snapshot" not in text
    assert "1 fail there, so they show the change" in text


def test_a_new_test_that_hangs_on_the_original_code_hangs_once(ctx, repo, monkeypatch):
    monkeypatch.setattr(finalcheck, "_room", lambda: True)
    monkeypatch.setattr(finalcheck, "GRACE_S", 3)
    runs = []
    real = finalcheck._Check._before

    async def counted(self, *a, **k):
        out = await real(self, *a, **k)
        # not one that had no time to start (a busy PC) or gave way to the other run
        if out is not None and out.code is None and out.seconds and not out.stopped:
            runs.append(1)
        return out

    monkeypatch.setattr(finalcheck._Check, "_before", counted)
    hang = "\n\ndef test_hang():\n    import time\n\n    time.sleep(60)\n"
    fix(repo, tests=TESTS + hang)
    check(ctx, new_tests=["tests/test_lib.py::test_hang"], related_tests=["tests"], timeout=12)
    assert len(runs) == 1


def test_an_absolute_path_outside_the_workspace_means_the_snapshot_too(ctx, repo):
    (repo / "pkg").mkdir()
    ctx.workspace = repo / "pkg"
    target = f"{repo.as_posix()}/tests/test_lib.py::test_sub"
    assert finalcheck._from_here(target, repo / "pkg", ctx) == "../tests/test_lib.py::test_sub"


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


@pytest.mark.skipif(os.name == "nt", reason="uses a detached sleep")
def test_nothing_a_test_started_outlives_the_check(ctx, repo):
    fix(repo)
    (repo / "tests" / "test_child.py").write_text(
        "import pathlib, subprocess\n\n\ndef test_child():\n"
        "    p = subprocess.Popen(['sleep', '300'])\n"
        "    pathlib.Path('child.pid').write_text(str(p.pid))\n"
    )
    out = check(ctx, related_tests=["tests/test_child.py"], pytest_args=["-s"])
    assert "[final_check: passed" in out.content
    pid = int((repo / "child.pid").read_text())
    stat = Path(f"/proc/{pid}/stat")
    assert not stat.exists() or stat.read_text().split()[2] == "Z"


# -- false alarms seen on recorded patches (verify probes) ---------------------------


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


def test_more_old_failures_than_can_be_named_are_compared_by_file(ctx, repo, monkeypatch):
    monkeypatch.setattr(finalcheck, "MAX_IDS", 5)
    many = "".join(f"\n\ndef test_n{i}():\n    assert False\n" for i in range(9))
    (repo / "tests" / "test_many.py").write_text(many.lstrip())
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "many")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo)
    text = check(ctx, related_tests=["tests"]).content
    assert "unknown" not in text
    assert "[final_check: passed" in text


def test_a_comparison_cut_short_keeps_what_it_learned(ctx, repo, monkeypatch):
    fix(repo, lib=FIXED.replace("a + b", "a + b + 1"))
    real = finalcheck._Check._on_original

    async def cut(self, *a, **k):
        out = await real(self, *a, **k)
        out.code = None
        out.cases.pop("tests/test_lib.py::test_old_bug")
        return out

    monkeypatch.setattr(finalcheck._Check, "_on_original", cut)
    text = check(ctx, related_tests=["tests"]).content
    assert "your change probably broke them: tests/test_lib.py::test_add" in text
    assert "original result unknown: tests/test_lib.py::test_old_bug" in text
    known = {i: s for (_, i), s in ctx.original.results.items()}
    assert known == {"tests/test_lib.py::test_add": "ok"}  # the other may be asked again


def test_old_failures_of_a_new_test_file_run_on_its_own_are_old_too(ctx, repo):
    # pytest leaves check_more.py out of `tests`, so it gets a run of its own
    (repo / "tests" / "check_more.py").write_text(TESTS)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "more")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo, tests=TESTS)
    (repo / "tests" / "check_more.py").write_text(TESTS + NEW)
    text = check(ctx, new_tests=["tests/check_more.py"], related_tests=["tests"]).content
    assert "New tests on your change: 2 passed." in text
    assert "tests/check_more.py::test_old_bug" in text
    assert "[final_check: passed" in text


def test_no_time_to_run_a_failure_again_is_no_proof(ctx, repo, monkeypatch):
    fix(repo, lib=FIXED.replace("a + b", "a + b + 1"))
    real = finalcheck._Check._pytest
    runs = []

    async def cut(self, targets, cwd, *a, **k):
        runs.append(1)
        if len(runs) == 3:  # change, original, change again
            assert cwd == repo
            return finalcheck.Outcome()
        return await real(self, targets, cwd, *a, **k)

    monkeypatch.setattr(finalcheck._Check, "_pytest", cut)
    text = check(ctx, related_tests=["tests"]).content
    assert len(runs) == 3
    assert "probably broke them" not in text
    assert "passed on a copy of the original code, no time to run them again" in text
    assert "[final_check: incomplete" in text


def test_an_old_failure_is_named_when_nothing_related_was_collected(ctx, repo):
    (repo / "tests" / "check_more.py").write_text(TESTS)
    (repo / "empty").mkdir()
    (repo / "empty" / "test_none.py").write_text("X = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "more")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo, tests=TESTS)
    (repo / "tests" / "check_more.py").write_text(TESTS + NEW)
    text = check(ctx, new_tests=["tests/check_more.py"], related_tests=["empty"]).content
    assert "test_old_bug" in text


# -- review of dev21 -----------------------------------------------------------------


def test_a_changed_test_that_still_fails_is_not_an_old_failure(ctx, repo):
    fix(repo, tests=TESTS.replace("== 0.3\n", "== 0.4\n"))
    text = check(ctx, new_tests=["tests/test_lib.py"], related_tests=["tests"]).content
    assert "New tests on your change: 1 passed, 1 failed" in text
    assert "[final_check: FAILED" in text


def test_moving_an_old_failure_does_not_make_it_new(ctx, repo):
    fix(repo, tests="# a comment\n\n" + TESTS.replace("  # fails before any change", "") + NEW)
    text = check(ctx, new_tests=["tests/test_lib.py"], related_tests=["tests"]).content
    assert "also failed on the original code: tests/test_lib.py::test_old_bug" in text
    assert "[final_check: passed" in text


def test_same_names_in_two_classes_are_two_tests(ctx, repo):
    one = "\n\nclass TestA:\n    def test_x(self):\n        assert False\n"
    (repo / "tests" / "test_c.py").write_text(one.lstrip())
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "classes")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    (repo / "tests" / "test_c.py").write_text((one + one.replace("TestA", "TestB")).lstrip())
    text = check(ctx, new_tests=["tests/test_c.py"]).content
    assert "New tests on your change: 1 failed" in text
    assert "also failed on the original code: tests/test_c.py::TestA::test_x" in text
    assert "[final_check: FAILED" in text


def test_a_new_file_that_fails_without_a_snapshot_place(ctx, repo, monkeypatch):
    async def nowhere(self, base):
        return None

    monkeypatch.setattr(finalcheck._Check, "_snapshot_place", nowhere)
    (repo / "tests" / "test_new.py").write_text("def test_new():\n    assert False\n")
    text = check(ctx, new_tests=["tests/test_new.py"], related_tests=["tests/test_lib.py"]).content
    assert "New tests on your change: 1 failed" in text
    assert "[final_check: FAILED" in text


def test_files_not_asked_for_may_be_asked_again(ctx, repo, monkeypatch):
    monkeypatch.setattr(finalcheck, "MAX_IDS", 2)
    for name in "abc":
        (repo / "tests" / f"test_{name}.py").write_text("def test_n():\n    assert False\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "three")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    files = [f"tests/test_{name}.py" for name in "abc"]
    text = check(ctx, related_tests=files).content
    assert "original result unknown: tests/test_c.py::test_n" in text
    text = check(ctx, related_tests=files[2:]).content
    assert "also failed on the original code: tests/test_c.py::test_n" in text


def test_files_compared_as_a_whole_tell_new_tests_and_broken_files(ctx, repo, monkeypatch):
    monkeypatch.setattr(finalcheck, "MAX_IDS", 1)
    broken = "from lib import mul\n\n\ndef test_m():\n    assert mul(1, 2) == 3\n"
    (repo / "tests" / "test_m.py").write_text(broken)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "broken")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    lib = FIXED + "\n\ndef mul(a, b):\n    return a * b\n"
    fix(repo, lib=lib, tests=TESTS + "\n\ndef test_late():\n    assert False\n")
    monkeypatch.setattr(finalcheck, "MAX_IDS", 2)
    text = check(ctx, related_tests=["tests"]).content
    assert "unknown" not in text
    assert "fail now: tests/test_lib.py::test_late" in text
    old = next(row for row in text.splitlines() if "also failed on the original" in row)
    assert "tests/test_m.py::test_m" in old
    assert "tests/test_lib.py::test_old_bug" in old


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


def test_a_file_whose_tests_all_skip_did_not_pass():
    run = finalcheck.Outcome(cases={"t.py::a": "skip", "u.py::a": "skip", "u.py::b": "bad"})
    assert finalcheck._state(run, "t.py") == "skip"
    assert finalcheck._state(run, "u.py") == "ok"  # it loads
    assert finalcheck._state(run, "v.py") == "unknown"


def test_new_tests_cut_in_the_common_run_are_said_to_be_cut(ctx, repo, monkeypatch):
    fix(repo)
    (repo / "tests" / "test_slow.py").write_text(
        "import time\n\n\ndef test_fast():\n    pass\n\n\ndef test_slow():\n    time.sleep(60)\n"
    )
    monkeypatch.setattr(finalcheck, "GRACE_S", 3)
    text = check(ctx, new_tests=["tests/test_slow.py"], timeout=12).content
    row = next(r for r in text.splitlines() if r.startswith("New tests on your change"))
    assert "time limit" in row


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


BASE = "class Base:\n    def test_x(self):\n        assert {}\n\n\nclass TestC(Base):\n    {}\n"


@pytest.mark.parametrize(
    ("before", "after", "verdict"),
    [
        (("1 == 2", "pass"), ("1 == 3", "pass"), "FAILED"),  # the inherited test was edited
        (("1 == 2", "pass"), ("1 == 2", "def test_new(self):\n        pass"), "passed"),
    ],
)
def test_an_inherited_test_is_judged_by_its_own_source(ctx, repo, before, after, verdict):
    (repo / "tests" / "test_c.py").write_text(BASE.format(*before))
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "classes")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    (repo / "tests" / "test_c.py").write_text(BASE.format(*after))
    text = check(ctx, new_tests=["tests/test_c.py"]).content
    assert f"[final_check: {verdict}" in text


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


def test_a_file_cut_when_run_again_did_not_pass(ctx, repo, monkeypatch):
    """The common run could not load it, alone it was stopped after its first test."""
    fix(repo)
    real = finalcheck._Check._pytest
    runs = []

    async def played(self, targets, cwd, *a, **k):
        runs.append(1)
        out = await real(self, targets, cwd, *a, **k)
        if len(runs) == 1:
            out.cases = {"tests/test_lib.py": "bad"}
            out.code = 1
        if len(runs) == 3:
            out.cases = {"tests/test_lib.py::test_add": "ok"}
            out.code = None
        return out

    monkeypatch.setattr(finalcheck._Check, "_pytest", played)
    text = check(ctx, related_tests=["tests"]).content
    assert len(runs) == 3
    assert "no time to run them again" in text
    assert "[final_check: incomplete" in text


def test_deselected_failures_are_not_new_ones(ctx, repo, monkeypatch):
    monkeypatch.setattr(finalcheck, "MAX_IDS", 2)
    slow = "".join(f"\n\n@pytest.mark.slow\ndef test_n{i}():\n    assert 0\n" for i in range(4))
    (repo / "tests" / "test_s.py").write_text(
        f"import pytest\n\n\ndef test_quick():\n    pass\n{slow}"
    )
    (repo / "pytest.ini").write_text('[pytest]\naddopts = -m "not slow"\nmarkers =\n    slow: x\n')
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "slow")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo)
    text = check(ctx, related_tests=["tests/test_s.py"], pytest_args=["-m", "slow"]).content
    assert "original result unknown" in text
    assert "[final_check: FAILED" not in text


def test_a_file_that_never_loaded_is_named_apart(ctx, repo):
    (repo / "tests" / "test_dead.py").write_text("import not_there\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "dead")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo)
    text = check(ctx, related_tests=["tests"]).content
    assert "cannot be loaded, neither on the original code: tests/test_dead.py\n" in text
    assert "also failed on the original code: tests/test_lib.py::test_old_bug\n" in text
    assert "[final_check: passed" in text


# -- review of dev25 -----------------------------------------------------------------


@pytest.mark.parametrize("related", [["tests/conftest.py", "tests/test_other.py"], []])
@pytest.mark.parametrize("whole", [False, True])
def test_a_new_test_that_was_deselected_is_not_verified(ctx, repo, related, whole):
    (repo / "tests" / "test_other.py").write_text("def test_o():\n    pass\n")
    (repo / "pytest.ini").write_text('[pytest]\naddopts = -m "not slow"\nmarkers =\n    slow: x\n')
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "ini")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo)
    (repo / "tests" / "test_slow.py").write_text(
        "import pytest\n\n\n@pytest.mark.slow\ndef test_s():\n    assert False\n"
    )
    slow = "tests/test_slow.py" + ("" if whole else "::test_s")
    text = check(
        ctx, new_tests=["tests/test_lib.py::test_sub", slow], related_tests=related
    ).content
    assert finalcheck.VERIFIED not in text
    assert "[final_check: FAILED" in text


def test_a_changed_helper_beside_a_new_test_is_no_failure(ctx, repo):
    fix(repo)
    (repo / "tests" / "helper.py").write_text("X = 1\n")
    text = check(ctx, new_tests=["tests/test_lib.py::test_sub", "tests/helper.py"]).content
    assert "No tests in: tests/helper.py" in text
    assert "[final_check: passed" in text


INHERITED = (
    "class Base:\n    def test_x(self):\n        assert {base}\n\n\n"
    "class TestC(Base):\n    limit = {limit}\n\n\n"
    "class TestD:\n    def test_x(self):\n        assert {other}\n"
)


@pytest.mark.parametrize(
    ("change", "verdict"),
    [
        ({"other": "2 > 1"}, "passed"),  # another class
        ({"limit": "2"}, "FAILED"),  # what the inherited test runs with
        ({"base": "1 > 3"}, "FAILED"),
    ],
)
def test_only_the_own_classes_decide_about_an_inherited_test(ctx, repo, change, verdict):
    old = {"base": "1 > 2", "limit": "1", "other": "1 > 0"}
    (repo / "tests" / "test_c.py").write_text(INHERITED.format(**old))
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "classes")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    (repo / "tests" / "test_c.py").write_text(INHERITED.format(**{**old, **change}))
    text = check(ctx, new_tests=["tests/test_c.py"]).content
    assert f"[final_check: {verdict}" in text


def test_an_inherited_test_edited_in_another_file_is_new(ctx, repo):
    base = "class Base:\n    def test_x(self):\n        assert {}\n"
    (repo / "tests" / "shared.py").write_text(base.format("1 > 2"))
    (repo / "tests" / "test_c.py").write_text(
        "from shared import Base\n\n\nclass TestC(Base):\n    pass\n"
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "classes")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo)
    text = check(ctx, new_tests=["tests/test_c.py"]).content
    assert "[final_check: passed" in text  # an old failure
    (repo / "tests" / "shared.py").write_text(base.format("1 > 3"))
    text = check(ctx, new_tests=["tests/test_c.py"]).content
    assert "[final_check: FAILED" in text


@pytest.mark.skipif(os.name != "nt", reason="the .exe of Windows")
def test_an_interpreter_named_without_exe(ctx, repo):
    scripts = repo / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_bytes(b"")
    found = finalcheck._interpreter(".venv/Scripts/python", ctx, repo)
    assert found == [str(scripts / "python.exe")]


def test_the_value_of_an_unknown_option_may_be_a_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    (tmp_path / "tests").mkdir()
    assert finalcheck._plain_options(["--envfile", ".env"]) == ["--envfile", ".env"]
    assert finalcheck._plain_options(["--runslow", "tests"]) == ["--runslow"]


# -- results of a run that is killed ---------------------------------------------------


def slow_file(ws, name, count, seconds):
    (ws / "tests" / name).write_text(
        "import time\nimport pytest\n\n\n"
        f"@pytest.mark.parametrize('n', range({count}))\n"
        f"def test_n(n):\n    time.sleep({seconds})\n"
    )


def test_a_killed_run_keeps_its_results_and_names_the_hanging_test(ctx, repo, monkeypatch):
    async def deaf(self, grace_s):  # as on Windows
        return False

    monkeypatch.setattr(ProcessRun, "interrupt", deaf)
    fix(repo)
    slow_file(repo, "test_hang.py", 1, 120)
    text = check(
        ctx,
        new_tests=["tests/test_lib.py::test_sub"],
        related_tests=["tests/test_lib.py", "tests/test_hang.py"],
        timeout=10,
    ).content
    assert "New tests on your change: 1 passed" in text
    assert "also failed on the original code: tests/test_lib.py::test_old_bug" in text
    assert "running when it was stopped: tests/test_hang.py::test_n[0]" in text
    assert "[final_check: passed as far as it ran" in text


def test_a_test_the_change_hangs_fails_the_check(ctx, repo):
    (repo / "tests" / "test_loop.py").write_text(
        "from lib import add\n\n\ndef test_loop():\n    n = 0\n"
        "    while add(n, 1) < 3:\n        n += 1\n"
    )
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "loop")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir / "b", ctx.shell)
    fix(repo, lib=FIXED.replace("return a + b", "return a + b if b != 1 else 0"))
    text = check(
        ctx,
        new_tests=["tests/test_lib.py::test_sub"],
        related_tests=["tests/test_loop.py"],
        timeout=10,
    ).content
    assert "running when it was stopped: tests/test_loop.py::test_loop" in text
    assert "do not end (alone, " in text
    assert "[final_check: FAILED" in text


def test_a_pytest_that_cannot_load_the_plugin_runs_without_it(ctx, repo, monkeypatch, tmp_path):
    monkeypatch.setattr(finalcheck, "PLUGIN", tmp_path / "nowhere" / "karox_live_report.py")
    fix(repo)
    text = check(
        ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests/test_lib.py"]
    ).content
    assert "New tests on your change: 1 passed." in text
    assert "importing plugin" not in text


def test_every_run_that_goes_on_at_once_does_without_the_plugin(ctx, repo, monkeypatch, tmp_path):
    monkeypatch.setattr(finalcheck, "PLUGIN", tmp_path / "nowhere" / "karox_live_report.py")
    one = finalcheck._Check(ctx, [PY], [], repo, time.monotonic() + 300)

    async def at_once():
        runs: list[ProcessRun] = []
        return await asyncio.gather(
            *(one._pytest(["tests/test_lib.py::test_add"], repo, together=runs) for _ in range(3))
        )

    outs = asyncio.run(at_once())
    assert [out.code for out in outs] == [0, 0, 0]
    assert all(list(out.cases.values()) == ["ok"] for out in outs)


def test_live_rows_are_named_as_in_the_junit_report(tmp_path):
    (tmp_path / "a.live").write_text(
        '["start", "tests/a/test_x.py::C::test_y[p::q/1]"]\n'
        '["ok", "tests/a/test_x.py::C::test_y[p::q/1]"]\n'
        '["bad", "tests/a/test_x.py::C::test_y[p::q/1]"]\n'
        '["end", "tests/a/test_x.py::C::test_y[p::q/1]"]\n'
        '["bad", "tests/test_broken.py"]\n["start", "tests/test_z.py::t"]\n'
        '["start", "b"]\n["end", "b"]\n["ok'
    )
    cases, running = finalcheck.read_live(tmp_path / "a.live")
    assert cases == {
        ("tests.a.test_x.C", "test_y[p::q/1]"): "bad",
        ("", "tests.test_broken"): "bad",
    }
    assert running == [("tests.test_z", "t")]
