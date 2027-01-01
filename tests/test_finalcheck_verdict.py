"""final_check: what counts as a pass, a regression, an old failure."""

import shutil
from pathlib import Path

import pytest
from tests.finalcheck_kit import FIXED, LIB, NEW, TESTS, check, fix, git

from karox6.core.prompt import BASE_PROMPT, FINAL_CHECK_PROMPT
from karox6.tools.baseline import Baseline
from karox6.tools.finalcheck import original, outcome, report, runner, targets

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

BASE = "class Base:\n    def test_x(self):\n        assert {}\n\n\nclass TestC(Base):\n    {}\n"


INHERITED = (
    "class Base:\n    def test_x(self):\n        assert {base}\n\n\n"
    "class TestC(Base):\n    limit = {limit}\n\n\n"
    "class TestD:\n    def test_x(self):\n        assert {other}\n"
)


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


def test_caches_of_the_test_run_are_no_changed_files(ctx, repo):
    """A model spent a step on deleting the __pycache__ that the check itself had made."""
    (repo / ".gitignore").unlink()
    fix(repo)
    (repo / "notes.txt").write_text("x")
    (repo / "__pycache__").mkdir(exist_ok=True)
    (repo / "__pycache__" / "lib.cpython-312.pyc").write_bytes(b"x")
    listed = check(ctx, new_tests=["tests/test_lib.py::test_sub"]).content.partition("Changed")[2]
    assert "?? notes.txt" in listed
    assert " M lib.py" in listed
    assert "__pycache__" not in listed


def test_only_weak_new_tests(ctx, repo):
    fix(repo, tests=TESTS + "\n\ndef test_weak():\n    assert add(2, 2) == 4\n")
    out = check(ctx, new_tests=["tests/test_lib.py::test_weak"])
    assert "all pass there too, so none of them shows the change" in out.content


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


def test_the_prompt_names_the_tool_only_with_the_flag():
    assert "final_check" not in BASE_PROMPT
    assert FINAL_CHECK_PROMPT.count("final_check") == 1
    assert "broader related tests" not in FINAL_CHECK_PROMPT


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
    assert targets.belongs(Path(path), Path(test)) is own


def test_new_tests_that_load_there_and_new_tests_that_do_not(ctx, repo):
    (repo / "lib.py").write_text(FIXED + "\n\ndef mul(a, b):\n    return a * b\n")
    (repo / "tests" / "test_mul.py").write_text(
        "from lib import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n"
    )
    for target in ("tests/test_mul.py", "tests/test_mul.py::test_mul"):
        out = check(ctx, new_tests=["tests/test_lib.py::test_add", target])
        assert "1 cannot be loaded or run there (ImportError" in out.content
        assert "all pass there too" not in out.content


def test_pytest_failing_without_a_failing_test_is_no_pass(ctx, repo):
    conftest = repo / "tests" / "conftest.py"
    conftest.write_text(
        conftest.read_text()
        + "\n\ndef pytest_sessionfinish(session):\n    session.exitstatus = 1\n"
    )
    out = check(ctx, related_tests=["tests/test_lib.py::test_add"])
    assert "not because of a failing test" in out.content
    assert "[final_check: FAILED" in out.content


def test_a_named_test_whose_file_does_not_import_has_failed(ctx, repo):
    (repo / "lib.py").write_text(LIB.replace("def add", "def plus"))
    out = check(
        ctx, related_tests=["tests/test_lib.py::test_add", "tests/test_lib.py::test_old_bug"]
    )
    assert "your change probably broke them: tests/test_lib.py" in out.content
    assert "exit code" not in out.content


def test_a_failed_check_is_never_called_verified(ctx, repo):
    new = {"new_tests": ["tests/test_lib.py::test_sub"], "related_tests": ["tests"]}
    fix(repo, lib=FIXED + "\n\nadd = None\n")
    text = check(ctx, **new).content
    assert "[final_check: FAILED" in text
    assert report.VERIFIED not in text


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


def test_many_tests_of_a_file_that_does_not_load_take_two_runs(ctx, repo, monkeypatch):
    many = "".join(f"\n\ndef test_n{i}():\n    assert twice(1) == 3\n" for i in range(12))
    (repo / "tests" / "test_twice.py").write_text("from lib import twice\n" + many)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "broken")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo, lib=FIXED + "\n\ndef twice(a):\n    return 2 * a\n")
    runs = []
    real = runner.Runner.pytest

    async def counted(self, targets, *a, **k):
        runs.append(len(targets))
        return await real(self, targets, *a, **k)

    monkeypatch.setattr(runner.Runner, "pytest", counted)
    text = check(ctx, related_tests=["tests/test_twice.py"]).content
    assert "also failed on the original code" in text
    assert len(runs) <= 3


def test_more_old_failures_than_can_be_named_are_compared_by_file(ctx, repo, monkeypatch):
    monkeypatch.setattr(original, "MAX_IDS", 5)
    many = "".join(f"\n\ndef test_n{i}():\n    assert False\n" for i in range(9))
    (repo / "tests" / "test_many.py").write_text(many.lstrip())
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "many")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    fix(repo)
    text = check(ctx, related_tests=["tests"]).content
    assert "unknown" not in text
    assert "[final_check: passed" in text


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


def test_files_not_asked_for_may_be_asked_again(ctx, repo, monkeypatch):
    monkeypatch.setattr(original, "MAX_IDS", 2)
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
    monkeypatch.setattr(original, "MAX_IDS", 1)
    broken = "from lib import mul\n\n\ndef test_m():\n    assert mul(1, 2) == 3\n"
    (repo / "tests" / "test_m.py").write_text(broken)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "broken")
    ctx.original = Baseline.snapshot(repo, ctx.session_dir, ctx.shell)
    lib = FIXED + "\n\ndef mul(a, b):\n    return a * b\n"
    fix(repo, lib=lib, tests=TESTS + "\n\ndef test_late():\n    assert False\n")
    monkeypatch.setattr(original, "MAX_IDS", 2)
    text = check(ctx, related_tests=["tests"]).content
    assert "unknown" not in text
    assert "fail now: tests/test_lib.py::test_late" in text
    old = next(row for row in text.splitlines() if "also failed on the original" in row)
    assert "tests/test_m.py::test_m" in old
    assert "tests/test_lib.py::test_old_bug" in old


def test_a_file_whose_tests_all_skip_did_not_pass():
    run = outcome.Outcome(cases={"t.py::a": "skip", "u.py::a": "skip", "u.py::b": "bad"})
    assert run.state("t.py") == "skip"
    assert run.state("u.py") == "ok"  # it loads
    assert run.state("v.py") == "unknown"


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


def test_deselected_failures_are_not_new_ones(ctx, repo, monkeypatch):
    monkeypatch.setattr(original, "MAX_IDS", 2)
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
    assert report.VERIFIED not in text
    assert "[final_check: FAILED" in text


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
