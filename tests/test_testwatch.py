"""Test watch: which test a silent pytest run is in; a wait ends early on a hung test."""

import asyncio
import re
import sys
import time
from pathlib import Path

from karox6.tools import jobs as jobs_mod
from karox6.tools import testwatch
from karox6.tools.jobs import JobOutputTool
from karox6.tools.shell import ShellTool
from karox6.tools.testwatch import PytestWatch, read_progress

PY = sys.executable.replace("\\", "/")
TESTS = (
    "import time\n\n\n"
    "def test_ok():\n    pass\n\n\n"
    "def test_bad():\n    assert False\n\n\n"
    "def test_hang():\n    time.sleep(300)\n"
)


def test_a_wait_ends_early_on_a_hung_test_and_names_it(ctx, monkeypatch):
    monkeypatch.setattr(testwatch, "HANG_S", 2.0)
    monkeypatch.setattr(jobs_mod, "WATCH_POLL_S", 0.5)
    (ctx.workspace / "test_w.py").write_text(TESTS)
    ctx.test_watch = PytestWatch.create(ctx.session_dir)

    async def scenario():
        command = f"{PY} -m pytest -q -p no:cacheprovider test_w.py 2>&1 | tail -1"
        started = await ShellTool(ctx.shell).run(
            {"command": command, "run_in_background": True}, ctx
        )
        job_id = started.meta["job_id"]
        t0 = time.monotonic()
        waited = await JobOutputTool().run({"job_id": job_id, "timeout": 120000}, ctx)
        took = time.monotonic() - t0
        await ctx.jobs.shutdown()
        return waited.content, took

    text, took = asyncio.run(scenario())
    assert took < 60, took
    assert "KaroX stopped waiting" in text, text
    assert "now in test_w.py::test_hang" in text
    assert "2 tests finished" in text
    assert "1 failed (test_w.py::test_bad)" in text


def test_no_plugin_where_it_could_change_the_run(ctx):
    watch = PytestWatch.create(ctx.session_dir)
    assert watch is not None
    assert watch.env("pytest -q | tail -1", {}) is not None
    for command in (
        "PYTHONPATH=src pytest",
        "python -I -m pytest",
        "tox -e py312 -- pytest",
        "docker exec app pytest",
        "make test",  # no pytest in the command: nothing to load into
    ):
        assert watch.env(command, {}) is None, command
    assert watch.env("pytest", {"PYTEST_PLUGINS": "x"}) is None
    extra, _ = watch.env("pytest", {"PYTHONPATH": "/a"})
    assert extra["PYTHONPATH"].startswith("/a")


def test_a_failed_load_is_owned_and_turns_the_watch_off(ctx):
    watch = PytestWatch.create(ctx.session_dir)
    assert watch is not None
    note = watch.load_failed('ImportError: Error importing plugin "karox_pytest_watch": boom')
    assert "KaroX's own" in note
    assert watch.off
    assert watch.env("pytest", {}) is None


def test_a_filtered_run_gets_the_failure_cause_without_a_rerun(ctx):
    """`| tail -1` hides why test_bad failed; the block names the error and where."""
    (ctx.workspace / "test_w.py").write_text(
        TESTS.split("def test_hang", maxsplit=1)[0].replace(
            "assert False", "assert 1 + 1 == 3, 'math broke'"
        )
    )
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    result = asyncio.run(
        ShellTool(ctx.shell).run(
            {
                "command": f"{PY} -m pytest -q -p no:cacheprovider test_w.py 2>&1 | tail -1",
                "timeout": 120000,
            },
            ctx,
        )
    )
    text = result.content
    assert "[KaroX pytest: exit 1; 1 passed, 1 failed]" in text, text
    assert "test_w.py::test_bad" in text
    assert "math broke" in text
    assert "test_w.py:9" in text
    assert not list((ctx.session_dir / "testwatch").glob("watch-*.log"))


def test_a_visible_cause_keeps_its_place_and_a_shown_pass_is_silent(ctx):
    (ctx.workspace / "test_w.py").write_text(TESTS.split("def test_hang", maxsplit=1)[0])
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    shown = asyncio.run(
        ShellTool(ctx.shell).run(
            {"command": f"{PY} -m pytest -q -p no:cacheprovider test_w.py", "timeout": 120000},
            ctx,
        )
    )
    assert "(error shown above; raised at test_w.py:9)" in shown.content, shown.content
    listed = re.search(r"\[KaroX: (\S+) lists the 1 failing test ids", shown.content)
    assert listed, shown.content
    full = Path(listed.group(1)).read_text(encoding="utf-8")
    assert "Failing tests (1):\ntest_w.py::test_bad" in full
    assert "===== test_w.py::test_bad [call]" in full
    assert "assert False" in full
    (ctx.workspace / "test_w.py").write_text("def test_ok():\n    pass\n")
    passing = asyncio.run(
        ShellTool(ctx.shell).run(
            {"command": f"{PY} -m pytest -q -p no:cacheprovider test_w.py", "timeout": 120000},
            ctx,
        )
    )
    assert "KaroX" not in passing.content
    hidden = _run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_w.py > /dev/null")
    assert "[KaroX pytest: exit 0; 1 passed, 0 failed]" in hidden.content, hidden.content


def test_the_block_carries_the_baseline_status(ctx):
    import subprocess

    (ctx.workspace / "lib.py").write_text("def sub(a, b):\n    return a - b\n")
    (ctx.workspace / "test_w.py").write_text(
        "from lib import sub\n\n\ndef test_sub():\n    assert sub(3, 1) == 2\n"
    )
    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
    ):
        subprocess.run(["git", *args], cwd=ctx.workspace, check=True, capture_output=True)
    from karox6.tools.baseline import Baseline

    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    (ctx.workspace / "lib.py").write_text("def sub(a, b):\n    return b - a\n")
    result = asyncio.run(
        ShellTool(ctx.shell).run(
            {
                "command": f"{PY} -m pytest -q -p no:cacheprovider test_w.py 2>&1 | tail -1",
                "timeout": 120000,
            },
            ctx,
        )
    )
    assert "test_w.py::test_sub | passed before this session's changes" in result.content
    assert "re-ran these failing tests" not in result.content  # one block, not two


def test_progress_from_a_watch_file(tmp_path):
    path = tmp_path / "w.log"
    path.write_text(
        "S 100.0 a.py::t1\nF 101.0 a.py::t1\nS 101.0 a.py::t[x y]\nX 102.0 a.py::t[x y]\n"
        "F 102.0 a.py::t[x y]\nS 102.0 a.py::t3\n"
    )
    progress = read_progress(path, now=130.0)
    assert progress is not None
    assert progress.finished == 2
    assert progress.failed == ["a.py::t[x y]"]
    assert progress.running == "a.py::t3"
    assert progress.running_s == 28.0


def test_a_test_that_runs_again_is_open_again(tmp_path):
    path = tmp_path / "w.log"
    path.write_text("S 100.0 a.py::t\nF 101.0 a.py::t\nS 102.0 a.py::t\n")
    progress = read_progress(path, now=200.0)
    assert progress is not None
    assert progress.finished == 1
    assert progress.running == "a.py::t"
    assert progress.running_s == 98.0


def test_a_pytest_started_by_a_test_does_not_write(ctx):
    """Only the outer run reports: a test that runs pytest itself inherits the environment."""
    (ctx.workspace / "test_outer.py").write_text(
        "import subprocess, sys\n\n\n"
        "def test_runs_inner(tmp_path):\n"
        "    (tmp_path / 'test_inner.py').write_text('def test_inner():\\n    pass\\n')\n"
        "    subprocess.run([sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',\n"
        "                    str(tmp_path)], check=True)\n"
    )
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    assert ctx.test_watch is not None
    extra, path = ctx.test_watch.env("pytest", {})
    import os
    import subprocess

    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_outer.py"],
        cwd=ctx.workspace,
        env={**os.environ, **extra},
        check=False,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    lines = path.read_text().splitlines()
    assert [line.split(" ", 2)[2] for line in lines if line.startswith("S")] == [
        "test_outer.py::test_runs_inner"
    ]


def test_a_foreground_command_moves_to_the_background_on_a_hung_test(ctx, monkeypatch):
    monkeypatch.setattr(testwatch, "HANG_S", 2.0)
    monkeypatch.setattr(testwatch, "POLL_S", 0.5)
    (ctx.workspace / "test_w.py").write_text(TESTS)
    ctx.test_watch = PytestWatch.create(ctx.session_dir)

    async def scenario():
        t0 = time.monotonic()
        result = await ShellTool(ctx.shell).run(
            {
                "command": f"{PY} -m pytest -q -p no:cacheprovider test_w.py 2>&1 | tail -1",
                "timeout": 300000,
            },
            ctx,
        )
        took = time.monotonic() - t0
        await ctx.jobs.shutdown()
        return result, took

    result, took = asyncio.run(scenario())
    assert took < 60, took
    assert "moved to background job" in result.content
    assert "KaroX stopped waiting" in result.content
    assert "test_w.py::test_hang" in result.content
    assert result.meta.get("timed_out") is True


def _commit(workspace):
    import subprocess

    for args in (
        ["init", "-q"],
        ["add", "."],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "base"],
    ):
        subprocess.run(["git", *args], cwd=workspace, check=True, capture_output=True)


def _run(ctx, command):
    return asyncio.run(ShellTool(ctx.shell).run({"command": command, "timeout": 120000}, ctx))


def test_the_baseline_runs_with_the_commands_own_options(ctx):
    """`-W error` makes a warning test fail before the change too: re-run without it, the
    test would pass and the block would call the failure new."""
    from karox6.tools.baseline import Baseline

    (ctx.workspace / "test_w.py").write_text(
        "import warnings\n\n\ndef test_warns():\n    warnings.warn('old warning')\n"
    )
    (ctx.workspace / "lib.py").write_text("X = 1\n")
    _commit(ctx.workspace)
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    (ctx.workspace / "lib.py").write_text("X = 2\n")
    result = _run(ctx, f"{PY} -m pytest -q -p no:cacheprovider -W error test_w.py | tail -1")
    assert "test_w.py::test_warns | failed before this session's changes too" in result.content, (
        result.content
    )


def test_a_test_file_untracked_at_the_start_is_not_called_new(ctx):
    from karox6.tools.baseline import Baseline

    (ctx.workspace / "lib.py").write_text("X = 1\n")
    _commit(ctx.workspace)
    (ctx.workspace / "test_w.py").write_text("def test_x():\n    assert False\n")  # untracked
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    result = _run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_w.py | tail -1")
    assert "test_w.py::test_x | not checked against" in result.content, result.content
    assert "not in the code before" not in result.content


def test_a_run_killed_before_its_summary_says_so(ctx):
    """`timeout 60 pytest ... | tail -1` hides exit 124; a killed pytest writes no summary."""
    (ctx.workspace / "test_w.py").write_text(
        "import os\n\n\ndef test_ok():\n    pass\n\n\n"
        "def test_bad():\n    assert False\n\n\ndef test_dies():\n    os._exit(3)\n"
    )
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    result = _run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_w.py 2>&1 | tail -1")
    text = result.content
    assert "[KaroX: pytest did not finish (killed or crashed before its summary)" in text, text
    assert "2 tests finished, 1 failed (test_w.py::test_bad)" in text
    assert "it was in test_w.py::test_dies" in text


def test_each_of_several_pytest_runs_is_reported(ctx):
    (ctx.workspace / "test_a.py").write_text("def test_a():\n    assert 1 == 2, 'first run'\n")
    (ctx.workspace / "test_b.py").write_text("def test_b():\n    assert 1 == 3, 'second run'\n")
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    base = f"{PY} -m pytest -q -p no:cacheprovider"
    result = _run(ctx, f"{base} test_a.py > /dev/null; {base} test_b.py | tail -1")
    text = result.content
    assert "[KaroX pytest run 1 of 2: exit 1; 0 passed, 1 failed]" in text, text
    assert "[KaroX pytest run 2 of 2: exit 1; 0 passed, 1 failed]" in text
    assert "first run" in text
    assert "second run" in text
    assert "lists the 2 failing test ids" in text


def test_a_group_names_each_status_it_holds():
    from karox6.tools.testwatch import Cause, RunReport, report_block

    causes = [Cause(f"t.py::test_{n}", "call", "t.py:1", "boom here") for n in "ab"]
    report = RunReport(".", causes, {"passed": 0, "failed": 2, "exit": 1})
    mixed = report_block(report, "", {"t.py::test_b": "pass"})
    assert "1 not checked against the code before this session's changes" in mixed, mixed
    assert "1 passed before this session's changes" in mixed
    same = report_block(report, "", {"t.py::test_a": "fail", "t.py::test_b": "fail"})
    assert "| all failed before this session's changes too" in same, same


def test_pytest_options_keep_what_can_change_an_outcome():
    from karox6.tools.baseline import pytest_options

    command = (
        "cd sub && python -m pytest -xvs -q -k 'not slow' -n 4 -c ci.ini -o a=b --tb=short "
        "-W error --reactor none tests/test_x.py::test_y --deselect t.py::z -p no:randomly "
        "2>&1 | tail -5"
    )
    assert pytest_options(command) == [
        "-c", "ci.ini", "-o", "a=b", "-W", "error", "--reactor", "none", "-p", "no:randomly",
    ]  # fmt: skip
    assert pytest_options("pytest --strict-markers tests/") == ["--strict-markers"]
    assert pytest_options("pytest -m 'unclosed") is None


def test_options_that_cannot_be_told_apart_give_no_claim():
    from karox6.tools.baseline import pytest_options

    assert pytest_options("pytest -qc ci.ini tests") is None
    assert pytest_options("pytest a.py; pytest b.py") is None
    assert pytest_options("PYTEST_ADDOPTS='-W error' pytest t.py") is None


def test_a_pytest_left_running_in_the_background_is_not_called_killed(ctx):
    (ctx.workspace / "test_w.py").write_text(
        "import time\n\n\ndef test_slow():\n    time.sleep(8)\n"
    )
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    command = f"{PY} -m pytest -q -p no:cacheprovider test_w.py > out.log 2>&1 & sleep 4"
    result = _run(ctx, command)
    assert "did not finish" not in result.content, result.content


def test_an_order_dependent_failure_is_not_called_a_regression(ctx):
    """test_b fails only after test_a ran: alone it passes before and after the change."""
    from karox6.tools.baseline import Baseline

    (ctx.workspace / "state.py").write_text("SEEN = []\n")
    (ctx.workspace / "test_w.py").write_text(
        "import state\n\n\ndef test_a():\n    state.SEEN.append(1)\n\n\n"
        "def test_b():\n    assert not state.SEEN, 'state leaked'\n"
    )
    (ctx.workspace / "lib.py").write_text("X = 1\n")
    _commit(ctx.workspace)
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    (ctx.workspace / "lib.py").write_text("X = 2\n")
    result = _run(ctx, f"{PY} -m pytest -q -p no:cacheprovider test_w.py 2>&1 | tail -1")
    assert "test_w.py::test_b | passes when run alone, before and after" in result.content, (
        result.content
    )


def test_a_reported_hang_is_reported_again_after_twice_its_time(tmp_path):
    path = tmp_path / "watch.log"
    start = time.time() - 100
    path.write_text(f"S {start:.1f} t.py::test_hang\n")
    reported: dict = {}
    first = PytestWatch.stuck(path, reported)
    assert first is not None
    assert first.running == "t.py::test_hang"
    assert PytestWatch.stuck(path, reported) is None  # not again at once
    key = next(iter(reported))
    reported[key] = 90.0  # it was reported at 90 s; now it has run 100 s: < 180
    assert PytestWatch.stuck(path, reported) is None
    reported[key] = 45.0  # ... and when twice that has passed, once more
    again = PytestWatch.stuck(path, reported)
    assert again is not None
    assert again.running_s >= 95


def test_no_claim_when_the_command_sets_a_variable_for_pytest(ctx):
    from karox6.tools.baseline import Baseline

    (ctx.workspace / "test_w.py").write_text(
        "import os\n\n\ndef test_mode():\n    assert os.environ.get('MODE') != 'x'\n"
    )
    _commit(ctx.workspace)
    ctx.baseline = Baseline.snapshot(ctx.workspace, ctx.session_dir, ctx.shell)
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    result = _run(ctx, f"MODE=x {PY} -m pytest -q -p no:cacheprovider test_w.py | tail -1")
    assert "[KaroX pytest: exit 1; 0 passed, 1 failed]" in result.content, result.content
    assert "before this session's changes" not in result.content
