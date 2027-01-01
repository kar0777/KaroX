"""Background commands and what they leave behind."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from types import SimpleNamespace

import pytest
from tests.tool_shell_kit import python

from karox6.tools.jobs import JobKillTool, JobListTool, JobOutputTool
from karox6.tools.proc import ProcessRun
from karox6.tools.shell import ShellTool


def test_job_output_timeout_implies_wait(ctx):
    async def scenario():
        started = await ShellTool(ctx.shell).run(
            {
                "command": python("import time; time.sleep(1); print('done')"),
                "run_in_background": True,
            },
            ctx,
        )
        job_id = started.meta["job_id"]
        peek = await JobOutputTool().run({"job_id": job_id, "timeout": 30000, "wait": False}, ctx)
        assert "running" in peek.content  # an explicit wait: false still returns at once
        waited = await JobOutputTool().run({"job_id": job_id, "timeout": 30000}, ctx)
        assert "done" in waited.content
        assert "exited with code 0" in waited.content

    asyncio.run(scenario())


def test_background_list_kill(ctx):
    async def scenario():
        result = await ShellTool(ctx.shell).run(
            {
                "command": python("import time; print('ready', flush=True); time.sleep(30)"),
                "run_in_background": True,
            },
            ctx,
        )
        job_id = result.meta["job_id"]
        job = ctx.jobs.get(job_id)
        assert job is not None
        for _ in range(100):
            if b"ready" in job.run.head:
                break
            await asyncio.sleep(0.05)
        assert b"ready" in job.run.head
        assert f"{job_id}: running" in (await JobListTool().run({}, ctx)).content
        assert "stopped" in (await JobKillTool().run({"job_id": job_id}, ctx)).content
        assert job.run.returncode is not None
        assert job.status == "killed"
        assert not ctx.jobs.drain_notices()

    asyncio.run(scenario())


def test_unknown_job(ctx):
    assert asyncio.run(JobOutputTool().run({"job_id": "999"}, ctx)).is_error


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_kill_reaches_a_child_the_shell_left_behind(ctx):
    async def scenario():
        run = await ProcessRun.start(
            ["bash", "-c", "sleep 300 & echo $!"],
            cwd=ctx.workspace,
            env=dict(os.environ),
            log_path=ctx.workspace / "left.log",
            command="left behind",
        )
        await asyncio.wait_for(run.exited(), 10)
        for _ in range(100):
            if run.head.strip():
                break
            await asyncio.sleep(0.02)
        assert not run.reader.done()  # the sleep still holds the output pipe
        await run.kill()
        return run, int(run.head.decode().strip())

    run, child = asyncio.run(scenario())
    for _ in range(100):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(child, 9)
        pytest.fail("the child the shell left behind survived kill()")
    assert run.killed is False  # the shell itself had exited on its own


def test_command_that_leaves_a_child_running_returns_when_the_shell_exits(ctx):
    """`server &` keeps the output pipe open; the call must not wait for its timeout."""
    if ctx.shell.kind != "bash":
        pytest.skip("bash syntax")

    async def scenario():
        started = time.monotonic()
        command = "sleep 30 & echo started"
        result = await ShellTool(ctx.shell).run({"command": command, "timeout": 20000}, ctx)
        took = time.monotonic() - started
        assert took < 5, f"took {took:.1f}s"
        assert result.meta.get("exit_code") == 0, result.content
        assert "started" in result.content
        # The child is tracked as a background job, so the session can stop it.
        job = ctx.jobs.get(result.meta["job_id"])
        assert job is not None
        assert job.status == "running"
        assert ctx.jobs.running() == [job]
        assert ctx.jobs.drain_notices() == []
        await ctx.jobs.shutdown()
        if sys.platform != "win32":  # Windows: the job object ends it with KaroX
            assert ctx.jobs.running() == []

    asyncio.run(scenario())


def test_job_output_waits_for_a_child_the_shell_left_writing(ctx):
    """`(tests > log; echo EXIT) &` exits the shell at once; a wait must wait for the child."""
    if ctx.shell.kind != "bash":
        pytest.skip("bash syntax")

    async def scenario():
        command = "(sleep 5; echo finished) & echo started"
        result = await ShellTool(ctx.shell).run({"command": command, "timeout": 20000}, ctx)
        job_id = result.meta["job_id"]
        started = time.monotonic()
        waited = await JobOutputTool().run({"job_id": job_id, "wait": True, "timeout": 20000}, ctx)
        took = time.monotonic() - started
        assert "finished" in waited.content, waited.content
        assert f"[job {job_id}: exited with code 0" in waited.content, waited.content
        assert took < 15, f"took {took:.1f}s"
        await ctx.jobs.shutdown()

    asyncio.run(scenario())


def test_cancelled_command_is_killed(ctx, monkeypatch):
    """Cancelling the run (Ctrl+C, karox_cancel) must not leave the command running."""
    from karox6.tools import shell as shell_module

    started = []
    real_start = shell_module.ProcessRun.start

    async def spy(*args, **kwargs):
        run = await real_start(*args, **kwargs)
        started.append(run)
        return run

    monkeypatch.setattr(shell_module.ProcessRun, "start", spy)

    async def scenario():
        command = python("import time; print('ready', flush=True); time.sleep(30)")
        task = asyncio.create_task(ShellTool(ctx.shell).run({"command": command}, ctx))
        for _ in range(200):
            if started and b"ready" in started[0].head:
                break
            await asyncio.sleep(0.05)
        assert started
        assert b"ready" in started[0].head
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return started[0]

    run = asyncio.run(scenario())
    assert run.killed
    assert run.returncode is not None


def test_list_empty(ctx):
    assert asyncio.run(JobListTool().run({}, ctx)).content == "No background jobs."


def test_kill_unknown(ctx):
    assert asyncio.run(JobKillTool().run({"job_id": "999"}, ctx)).is_error


def test_finished_reported_jobs_are_forgotten_beyond_a_limit():
    from types import SimpleNamespace

    from karox6.tools.jobs import KEEP_FINISHED, JobManager

    jobs = JobManager()
    done = SimpleNamespace(active=False, returncode=0, killed=False, flooded=False, command="true")
    for _ in range(KEEP_FINISHED + 10):
        jobs.register(done)  # type: ignore[arg-type]
        jobs.drain_notices()
    running = jobs.register(
        SimpleNamespace(active=True, returncode=None, flooded=False, command="sleep")
    )
    assert len(jobs._jobs) == KEEP_FINISHED + 1
    assert jobs.get("1") is None
    assert jobs.get(str(KEEP_FINISHED + 10)) is not None
    assert jobs.get(running.id) is running


def test_job_kill_stops_a_child_after_the_shell_exited(ctx):
    class Lingering:
        returncode = 0
        active = True
        killed = False
        kills = 0

        async def kill(self):
            self.kills += 1
            self.active = False

    run = Lingering()
    job = ctx.jobs.register(run)
    result = asyncio.run(JobKillTool().run({"job_id": job.id}, ctx))
    assert run.kills == 1
    # Windows does not tell whose child it was, so it cannot be stopped there: said so
    wanted = "may still run" if sys.platform == "win32" else "stopped"
    assert wanted in result.content
    again = asyncio.run(JobKillTool().run({"job_id": job.id}, ctx))
    assert "already finished" in again.content


def test_job_read_keeps_a_split_utf8_character_for_the_next_read(tmp_path):
    from karox6.tools.jobs import JobManager, incomplete_utf8_tail

    assert incomplete_utf8_tail("aб".encode()[:-1]) == 1
    assert incomplete_utf8_tail("😀".encode()[:3]) == 3
    assert incomplete_utf8_tail("aб".encode()) == 0
    assert incomplete_utf8_tail(b"abc") == 0
    assert incomplete_utf8_tail(bytes([97, 98, 0xFF])) == 0  # invalid: never held back
    assert incomplete_utf8_tail(bytes([97, 98, 0xC0])) == 0

    log = tmp_path / "job.log"
    word = "проекты".encode()
    log.write_bytes(word[:5])  # ends in the middle of the third letter

    class Run:
        active = True
        log_path = log
        command = "x"

        def _flush_log(self):
            pass

    class Job:
        id = 1
        read_offset = 0
        held_bytes = 0
        run = Run()

    manager = JobManager()
    job = Job()
    first = asyncio.run(manager.read_new(job, tmp_path))
    assert first == "пр"
    stalled = Job()  # no continuation arrives: the held byte is shown, not kept forever
    assert asyncio.run(manager.read_new(stalled, tmp_path)) == "пр"
    assert asyncio.run(manager.read_new(stalled, tmp_path)) == "\N{REPLACEMENT CHARACTER}"
    log.write_bytes(word)
    job.run.active = False
    second = asyncio.run(manager.read_new(job, tmp_path))
    assert second == "оекты"


def test_a_look_at_a_job_whose_shell_left_does_not_hide_its_end(ctx):
    """`(sleep 1; echo DONE) &`: the shell ends at once, its child writes on."""

    async def scenario():
        run = SimpleNamespace(
            flooded=False,
            active=True,
            returncode=0,
            command="serve &",
            log_path=ctx.session_dir / "log.txt",
            elapsed_s=1.0,
            silent_s=0.0,
            killed=False,
            _flush_log=lambda: None,
        )
        ctx.session_dir.mkdir(parents=True, exist_ok=True)
        run.log_path.write_text("", encoding="utf-8")
        job = ctx.jobs.register(run)
        peek = await JobOutputTool().run({"job_id": job.id}, ctx)
        assert "running" in peek.content
        run.active = False
        run.log_path.write_text("DONE\n", encoding="utf-8")
        assert "DONE" in "".join(ctx.jobs.drain_notices())

    asyncio.run(scenario())


RUSSIAN = ("cp866", "cp1251")


@pytest.mark.parametrize("page", RUSSIAN)
def test_output_in_a_windows_code_page_is_readable(page):
    from karox6.tools.proc import decode_output

    said = "Ответ от 127.0.0.1: число байт=32\r\nФайл не найден: отчёт.txt\r\n"
    assert decode_output(said.encode(page), RUSSIAN) == said
    mixed = "сборка →\n".encode() + said.encode(page) + "готово ✓\n".encode()
    assert decode_output(mixed, RUSSIAN) == f"сборка →\n{said}готово ✓\n"


def test_western_pages_are_told_apart():
    from karox6.tools.proc import decode_output

    said = 'Der Befehl "zürück" wurde nicht gefunden, größere Änderung nötig\n'
    for page in ("cp850", "cp1252"):
        assert decode_output(said.encode(page), ("cp850", "cp1252")) == said


def test_cut_utf8_and_binary_output_are_not_taken_for_a_code_page():
    from karox6.tools.proc import decode_output

    whole = "привет мир\nещё строка".encode()
    assert decode_output(whole[1:-1], RUSSIAN) == "\ufffdривет мир\nещё строк\ufffd"
    assert decode_output(b"\x00\x01\xff\xfe\n", RUSSIAN) == "\x00\x01\ufffd\ufffd\n"
    assert decode_output("да\n".encode("cp866"), ()) == "\ufffd\ufffd\n"


def test_a_silent_running_job_is_mentioned_now_and_then():
    from types import SimpleNamespace

    from karox6.tools.jobs import JobManager

    jobs = JobManager()
    run = SimpleNamespace(active=True, returncode=None, killed=False, command="python -")
    jobs.register(run)  # type: ignore[arg-type]
    said = {}
    for minutes in (1, 14, 15, 16, 59, 60, 61, 239, 240):
        run.silent_s = minutes * 60
        said[minutes] = jobs.drain_notices()
    assert [minutes for minutes, notes in said.items() if notes] == [15, 60, 240]
    assert "job 1 still runs and has printed nothing for 15 min: python -." in said[15][0]
    assert "job_kill" in said[15][0]
    run.silent_s = 5  # it printed something
    assert jobs.drain_notices() == []
