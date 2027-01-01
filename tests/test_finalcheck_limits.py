"""final_check: time, memory and a stop."""

import asyncio
import shutil
import subprocess
import sys
import time

import pytest
from tests.finalcheck_kit import FIXED, PY, TESTS, check, fix

from karox6.tools import memuse
from karox6.tools.finalcheck import FinalCheckTool, original, outcome, report, runner

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def test_the_time_limit_stops_the_run(ctx, repo, monkeypatch):
    (repo / "tests" / "test_slow.py").write_text(
        "import time\n\n\ndef test_slow():\n    time.sleep(60)\n"
    )
    out = check(ctx, related_tests=["tests/test_slow.py"], timeout=10)
    assert "stopped at the time limit" in out.content
    assert "[final_check: FAILED" in out.content


def test_too_much_memory_side_by_side_runs_in_turn(ctx, repo, monkeypatch):
    monkeypatch.setattr("karox6.tools.finalcheck.check.room", lambda: True)
    monkeypatch.setattr(runner, "SAMPLE_S", 0.05)
    monkeypatch.setattr(runner, "tree_rss_mb", lambda _pid: 1000)
    fix(repo)
    out = check(ctx, new_tests=["tests/test_lib.py::test_sub"], related_tests=["tests"])
    assert "1 fail there, so they show the change" in out.content
    assert "[final_check: passed" in out.content


def test_room_needs_cores_and_free_memory(monkeypatch):
    monkeypatch.setattr(runner.os, "cpu_count", lambda: 4)
    for free, room in ((8000, True), (1000, False), (None, False)):
        monkeypatch.setattr(runner, "available_mb", lambda free=free: free)
        assert runner.room() is room
    monkeypatch.setattr(runner.os, "cpu_count", lambda: 2)
    monkeypatch.setattr(runner, "available_mb", lambda: 8000)
    assert not runner.room()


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


def test_a_cancel_while_the_tests_are_laid_restores_the_snapshot(ctx, repo, monkeypatch):
    fix(repo)
    lay = original.OriginalCode.lay_tests

    def slow(self, *args):
        lay(self, *args)

        time.sleep(0.6)

    monkeypatch.setattr(original.OriginalCode, "lay_tests", slow)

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
    monkeypatch.setattr("karox6.tools.finalcheck.check.room", lambda: True)
    monkeypatch.setattr(runner, "SAMPLE_S", 0.05)
    monkeypatch.setattr(runner, "tree_rss_mb", lambda _pid: 1000)
    monkeypatch.setattr(runner.ProcessRun, "active", property(lambda self: False))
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


def test_new_tests_cut_by_the_time_limit_are_said_to_be_cut(ctx, repo, monkeypatch):
    fix(repo)
    (repo / "tests" / "check_slow.py").write_text(
        "import time\n\n\ndef test_fast():\n    from lib import sub\n\n"
        "    assert sub(3, 1) == 2\n\n\ndef test_slow():\n    time.sleep(60)\n"
    )
    monkeypatch.setattr(runner, "GRACE_S", 3)
    text = check(
        ctx, new_tests=["tests/check_slow.py"], related_tests=["tests"], timeout=12
    ).content
    assert "[final_check: passed," not in text
    assert "time limit" in text
    assert report.VERIFIED not in text


def test_a_comparison_cut_short_keeps_what_it_learned(ctx, repo, monkeypatch):
    fix(repo, lib=FIXED.replace("a + b", "a + b + 1"))
    real = original.OriginalCode.run

    async def cut(self, *a, **k):
        out = await real(self, *a, **k)
        out.code = None
        out.cases.pop("tests/test_lib.py::test_old_bug")
        return out

    monkeypatch.setattr(original.OriginalCode, "run", cut)
    text = check(ctx, related_tests=["tests"]).content
    assert "your change probably broke them: tests/test_lib.py::test_add" in text
    assert "original result unknown: tests/test_lib.py::test_old_bug" in text
    known = {i: s for (_, i), s in ctx.original.results.items()}
    assert known == {"tests/test_lib.py::test_add": "ok"}  # the other may be asked again


def test_no_time_to_run_a_failure_again_is_no_proof(ctx, repo, monkeypatch):
    fix(repo, lib=FIXED.replace("a + b", "a + b + 1"))
    real = runner.Runner.pytest
    runs = []

    async def cut(self, targets, cwd, *a, **k):
        runs.append(1)
        if len(runs) == 3:  # change, original, change again
            assert cwd == repo
            return outcome.Outcome()
        return await real(self, targets, cwd, *a, **k)

    monkeypatch.setattr(runner.Runner, "pytest", cut)
    text = check(ctx, related_tests=["tests"]).content
    assert len(runs) == 3
    assert "probably broke them" not in text
    assert "passed on a copy of the original code, no time to run them again" in text
    assert "[final_check: incomplete" in text


def test_new_tests_cut_in_the_common_run_are_said_to_be_cut(ctx, repo, monkeypatch):
    fix(repo)
    (repo / "tests" / "test_slow.py").write_text(
        "import time\n\n\ndef test_fast():\n    pass\n\n\ndef test_slow():\n    time.sleep(60)\n"
    )
    monkeypatch.setattr(runner, "GRACE_S", 3)
    text = check(ctx, new_tests=["tests/test_slow.py"], timeout=12).content
    row = next(r for r in text.splitlines() if r.startswith("New tests on your change"))
    assert "time limit" in row


def test_a_file_cut_when_run_again_did_not_pass(ctx, repo, monkeypatch):
    """The common run could not load it, alone it was stopped after its first test."""
    fix(repo)
    real = runner.Runner.pytest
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

    monkeypatch.setattr(runner.Runner, "pytest", played)
    text = check(ctx, related_tests=["tests"]).content
    assert len(runs) == 3
    assert "no time to run them again" in text
    assert "[final_check: incomplete" in text


def test_the_memory_of_a_stranger_is_not_counted():
    """Seen on Windows: process 7 had the number of a launcher that had ended, and the
    browser that one had started (8) made two small test runs look too large."""
    children = {7: [8, 9], 9: [10, 7], 8: [11], 10: [12]}
    about = {7: (100, 1), 8: (50, 1000), 9: (100, 2), 10: (120, 4), 11: (130, 2000)}
    assert memuse.family(7, children, about.get) == 7  # 12 ended meanwhile
    assert memuse.family(5, children, about.get) == 0


def test_a_run_that_has_ended_is_not_measured(monkeypatch):
    class Run:
        def __init__(self, pid, returncode):
            self.pid, self.returncode, self.active = pid, returncode, True

    monkeypatch.setattr(runner, "tree_rss_mb", {1: 100, 2: 5000, 3: 650}.get)
    small, ended, large = Run(1, None), Run(2, 0), Run(3, None)
    assert not asyncio.run(runner._too_large(small, [small, ended]))
    assert asyncio.run(runner._too_large(small, [small, large]))
