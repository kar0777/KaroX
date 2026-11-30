"""Test watch: which test a silent pytest run is in; a wait ends early on a hung test."""

import asyncio
import sys
import time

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
    assert "stopped waiting early" in text, text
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


def test_a_finished_foreground_run_reports_nothing_extra_and_leaves_no_file(ctx):
    (ctx.workspace / "test_w.py").write_text(TESTS.split("def test_hang", maxsplit=1)[0])
    ctx.test_watch = PytestWatch.create(ctx.session_dir)
    result = asyncio.run(
        ShellTool(ctx.shell).run(
            {"command": f"{PY} -m pytest -q -p no:cacheprovider test_w.py", "timeout": 120000},
            ctx,
        )
    )
    assert "1 failed, 1 passed" in result.content
    assert "KaroX" not in result.content
    assert not list((ctx.session_dir / "testwatch").glob("watch-*.log"))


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
    assert "stopped waiting early" in result.content
    assert "test_w.py::test_hang" in result.content
    assert result.meta.get("timed_out") is True
