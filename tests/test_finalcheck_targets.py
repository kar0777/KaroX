"""final_check: which tests run, with which interpreter and options."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from tests.finalcheck_kit import FIXED, LIB, NEW, TESTS, check, fix, git, snapshot

from karox6.tools import baseline
from karox6.tools.baseline import Baseline
from karox6.tools.finalcheck import runner, targets
from karox6.tools.finalcheck.targets import PYTHON_CMD

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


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
    assert targets.merged(new, related, tmp_path) == want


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


def test_a_launcher_is_asked_for_its_interpreter_once(ctx, repo, monkeypatch):
    """`uv run` in the snapshot would build an environment for it."""
    real, seen = runner.ProcessRun.start, []

    async def start(argv, **kwargs):
        seen.append((Path(argv[0]).stem, Path(kwargs["cwd"])))
        if argv[0] == "uv":
            argv = [sys.executable, *argv[3:]]
        return await real(argv, **kwargs)

    monkeypatch.setattr(runner.ProcessRun, "start", start)
    monkeypatch.setattr(runner.shutil, "which", lambda name, path=None: None)
    fix(repo)
    out = check(ctx, python="uv run python", new_tests=["tests/test_lib.py::test_sub"])
    assert "1 fail there" in out.content
    assert {cwd for name, cwd in seen if name == "uv"} == {repo}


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
    assert targets.plain_options(given) == want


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
    got = targets.interpreter("bin/python", ctx, repo / "back")
    assert got == [str(place / "python")]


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


@pytest.mark.skipif(os.name != "nt", reason="the .exe of Windows")
def test_an_interpreter_named_without_exe(ctx, repo):
    scripts = repo / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_bytes(b"")
    found = targets.interpreter(".venv/Scripts/python", ctx, repo)
    assert found == [str(scripts / "python.exe")]


def test_the_value_of_an_unknown_option_may_be_a_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("")
    (tmp_path / "tests").mkdir()
    assert targets.plain_options(["--envfile", ".env"]) == ["--envfile", ".env"]
    assert targets.plain_options(["--runslow", "tests"]) == ["--runslow"]
