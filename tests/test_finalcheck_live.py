"""final_check: tests that hang and the report a run writes while it goes on."""

import asyncio
import os
import shutil
import time
from pathlib import Path

import pytest
from tests.finalcheck_kit import FIXED, NEW, PY, TESTS, check, fix, git

from karox6.tools import baseline
from karox6.tools.baseline import Baseline
from karox6.tools.finalcheck import original, outcome, report, runner
from karox6.tools.proc import ProcessRun

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def slow_file(ws, name, count, seconds):
    (ws / "tests" / name).write_text(
        "import time\nimport pytest\n\n\n"
        f"@pytest.mark.parametrize('n', range({count}))\n"
        f"def test_n(n):\n    time.sleep({seconds})\n"
    )


@pytest.mark.parametrize("room", [True, False])
def test_a_good_change_passes_in_one_call(ctx, repo, monkeypatch, room):
    monkeypatch.setattr("karox6.tools.finalcheck.check.room", lambda: room)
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


def test_a_new_test_that_passes_without_the_change_is_named(ctx, repo):
    weak = "\n\ndef test_weak():\n    assert add(2, 2) == 4\n"
    fix(repo, tests=TESTS.partition("\n\n\ndef test_old")[0] + NEW + weak)
    out = check(ctx, new_tests=["tests/test_lib.py"])
    assert "1 fail there" in out.content
    assert "added or changed, but pass there too: tests/test_lib.py::test_weak" in out.content
    assert "test_add" not in out.content  # it was there before


def test_all_tests_on_the_change_share_one_run(ctx, repo, monkeypatch):
    real, seen = runner.Runner.pytest, []

    async def spy(self, targets, cwd, *args, **kwargs):
        seen.append((list(targets), cwd == self.cwd))
        return await real(self, targets, cwd, *args, **kwargs)

    monkeypatch.setattr(runner.Runner, "pytest", spy)
    fix(repo, tests=TESTS.partition("\n\n\ndef test_old")[0] + NEW)
    out = check(ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests"])
    assert "[final_check: passed" in out.content
    assert sorted(seen, key=str) == [(["tests"], True), (["tests/test_lib.py::test_sub"], False)]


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


def test_a_test_file_the_change_broke(ctx, repo):
    (repo / "lib.py").write_text(FIXED.replace("def add", "def plus"))
    out = check(ctx, related_tests=["tests"])
    assert "your change probably broke them: tests/test_lib.py" in out.content
    assert "[final_check: FAILED" in out.content


def test_a_snapshot_when_only_file_times_changed(ctx, repo, monkeypatch):
    """`git stash create` refuses in a fresh container until the index is refreshed."""
    real, calls = baseline.git, []

    def git_(root, *args, **kwargs):
        calls.append(args[0])
        done = real(root, *args, **kwargs)
        if args[0] == "stash" and "status" not in calls:
            done.returncode = 1
        return done

    monkeypatch.setattr(baseline, "git", git_)
    assert Baseline.snapshot(repo, ctx.session_dir, ctx.shell) is not None


def test_a_test_interrupted_midway_has_no_result(tmp_path):
    report = tmp_path / "r.xml"
    report.write_text(
        '<testsuites><testsuite><testcase classname="a" name="t" time="1"/>'
        '<testcase time="0.0"/></testsuite></testsuites>'
    )
    assert outcome.read_cases(report) == {("a", "t"): "ok"}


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
    assert (report.VERIFIED in text) is said


def test_without_room_a_slow_check_still_compares_the_new_test(ctx, repo, monkeypatch):
    monkeypatch.setattr("karox6.tools.finalcheck.check.room", lambda: False)
    monkeypatch.setattr(runner, "GRACE_S", 3)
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
    monkeypatch.setattr("karox6.tools.finalcheck.check.room", lambda: True)
    monkeypatch.setattr(runner, "GRACE_S", 3)
    monkeypatch.setattr("karox6.tools.finalcheck.check.AFTER_S", 10)
    runs = []
    real = original.OriginalCode.with_tests

    async def counted(self, *a, **k):
        out = await real(self, *a, **k)
        # not one that had no time to start (a busy PC) or gave way to the other run
        if out is not None and out.code is None and out.seconds and not out.stopped:
            runs.append(1)
        return out

    monkeypatch.setattr(original.OriginalCode, "with_tests", counted)
    hang = "\n\ndef test_hang():\n    import time\n\n    time.sleep(60)\n"
    fix(repo, tests=TESTS + hang)
    check(ctx, new_tests=["tests/test_lib.py::test_hang"], related_tests=["tests"], timeout=12)
    assert len(runs) == 1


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


def test_a_changed_test_that_still_fails_is_not_an_old_failure(ctx, repo):
    fix(repo, tests=TESTS.replace("== 0.3\n", "== 0.4\n"))
    text = check(ctx, new_tests=["tests/test_lib.py"], related_tests=["tests"]).content
    assert "New tests on your change: 1 passed, 1 failed" in text
    assert "[final_check: FAILED" in text


def test_a_changed_helper_beside_a_new_test_is_no_failure(ctx, repo):
    fix(repo)
    (repo / "tests" / "helper.py").write_text("X = 1\n")
    text = check(ctx, new_tests=["tests/test_lib.py::test_sub", "tests/helper.py"]).content
    assert "No tests in: tests/helper.py" in text
    assert "[final_check: passed" in text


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
    monkeypatch.setattr(runner, "PLUGIN", tmp_path / "nowhere" / "karox_live_report.py")
    fix(repo)
    text = check(
        ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests/test_lib.py"]
    ).content
    assert "New tests on your change: 1 passed." in text
    assert "importing plugin" not in text


def test_every_run_that_goes_on_at_once_does_without_the_plugin(ctx, repo, monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "PLUGIN", tmp_path / "nowhere" / "karox_live_report.py")
    one = runner.Runner(ctx, [PY], [], repo, time.monotonic() + 300)

    async def at_once():
        runs: list[ProcessRun] = []
        return await asyncio.gather(
            *(
                one.pytest(["tests/test_lib.py::test_add"], repo, runner.How(together=runs))
                for _ in range(3)
            )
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
    cases, running = outcome.read_live(tmp_path / "a.live")
    assert cases == {
        ("tests.a.test_x.C", "test_y[p::q/1]"): "bad",
        ("", "tests.test_broken"): "bad",
    }
    assert running == [("tests.test_z", "t")]


def test_a_snapshot_that_fails_midway_still_tells_old_tests_from_new_ones(ctx, repo, monkeypatch):
    async def fails(self, *_args):
        self.broken = True

    monkeypatch.setattr(Baseline, "_prepare", fails)
    fix(repo, lib=FIXED.replace("return a + b", "return a - b"))  # breaks a test that was there
    text = check(ctx, new_tests=["tests/test_lib.py"], related_tests=["tests"]).content
    assert "New tests on your change: 1 passed." in text
    assert "original result unknown" in text
