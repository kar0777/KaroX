"""Windows: what KaroX starts ends with it, even when KaroX is killed outright."""

from __future__ import annotations

import ctypes
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from karox6.lifetime import _extended_limits, bind_to_karox
from karox6.tools.proc import kill_tree


@pytest.mark.skipif(sys.maxsize < 2**32, reason="64-bit layout")
def test_job_limit_structure_has_the_windows_layout() -> None:
    assert ctypes.sizeof(_extended_limits()) == 144


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX")
def test_no_job_outside_windows() -> None:
    assert bind_to_karox(1) is False


def _alive(pid: int) -> bool:
    out = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return str(pid) in out.split()


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows")
@pytest.mark.parametrize("mode", ["direct", "spawner", "breakaway"])
def test_hard_killed_karox_takes_its_commands_along(tmp_path: Path, mode: str) -> None:
    """A command dies with KaroX, also a child it starts at once and leaves behind (born in
    the job, no assignment race); a program that asks to detach (CREATE_BREAKAWAY_FROM_JOB,
    like an editor launched by a libuv tool) may still start and stay."""
    pid_file = tmp_path / "pid.txt"
    code = textwrap.dedent(
        """
        import asyncio, os, sys
        from pathlib import Path
        from karox6.tools.proc import ProcessRun

        SLEEPER = (
            "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); "
            "time.sleep(300)"
        )
        SPAWN = (
            "import subprocess, sys; subprocess.Popen([sys.executable, '-c', sys.argv[1], "
            "sys.argv[2]], creationflags=int(sys.argv[3]))"
        )
        BREAKAWAY_DETACHED = str(0x01000000 | 0x00000008)

        async def main():
            pid_file, log, mode = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
            argv = {
                "direct": [sys.executable, "-c", SLEEPER, pid_file],
                "spawner": [sys.executable, "-c", SPAWN, SLEEPER, pid_file, "0"],
                "breakaway": [sys.executable, "-c", SPAWN, SLEEPER, pid_file, BREAKAWAY_DETACHED],
            }[mode]
            await ProcessRun.start(argv, cwd=log.parent, env=dict(os.environ), log_path=log,
                                   command="sleeper")
            await asyncio.sleep(300)

        asyncio.run(main())
        """
    )
    karox = subprocess.Popen(
        [sys.executable, "-c", code, str(pid_file), str(tmp_path / "cmd.log"), mode],
        stdin=subprocess.DEVNULL,
    )
    child = 0
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not child:
            text = pid_file.read_text() if pid_file.exists() else ""
            child = int(text) if text.strip() else 0
            time.sleep(0.1)
        assert child, "the command never started"
        assert _alive(child)
        karox.kill()  # TerminateProcess: no cleanup code runs in KaroX
        karox.wait(timeout=10)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _alive(child):
            time.sleep(0.1)
        if mode == "breakaway":
            assert _alive(child), "a program that detached itself was killed"
        else:
            assert not _alive(child), "the command outlived a hard-killed KaroX"
    finally:
        if karox.poll() is None:
            karox.kill()
        if child and _alive(child):
            subprocess.run(["taskkill", "/F", "/PID", str(child)], capture_output=True, check=False)


def test_commands_run_below_normal_priority_unless_asked(monkeypatch, tmp_path: Path) -> None:
    import asyncio

    from karox6.lifetime import child_priority
    from karox6.tools.proc import ProcessRun

    monkeypatch.setenv("KAROX_COMMAND_PRIORITY", "normal")
    assert child_priority() == getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0)
    monkeypatch.delenv("KAROX_COMMAND_PRIORITY")
    if sys.platform != "win32":
        assert child_priority() == 0
        return
    assert child_priority() == subprocess.BELOW_NORMAL_PRIORITY_CLASS
    probe = (
        "import ctypes; k = ctypes.windll.kernel32; "
        "k.GetCurrentProcess.restype = ctypes.c_void_p; "
        "k.GetPriorityClass.argtypes = [ctypes.c_void_p]; "
        "print(hex(k.GetPriorityClass(k.GetCurrentProcess())))"
    )

    async def run() -> str:
        started = await ProcessRun.start(
            [sys.executable, "-c", probe],
            cwd=tmp_path,
            env=dict(__import__("os").environ),
            log_path=tmp_path / "log.txt",
            command="probe",
        )
        await started.wait(30)
        return started.output_text()[0]

    assert "0x4000" in asyncio.run(run())  # BELOW_NORMAL_PRIORITY_CLASS, inherited


@pytest.mark.skipif(sys.platform != "win32", reason="taskkill is Windows'")
@pytest.mark.parametrize("answer", ["none in time", "an error"])
def test_a_process_ends_even_if_taskkill_fails(monkeypatch, answer):
    """On a busy PC taskkill took longer than its time, or could not run at all (no memory
    left): the process ran on."""
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])

    def stuck(*_args, **_kwargs):
        if answer == "an error":
            return subprocess.CompletedProcess("taskkill", 0xC0000142, b"", b"")
        raise subprocess.TimeoutExpired("taskkill", 15)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "run", stuck)
            kill_tree(child.pid)
        child.wait(5)
    finally:
        child.kill()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_commands_of_a_background_karox_can_be_interrupted() -> None:
    child = "import signal; print(signal.getsignal(signal.SIGINT) is signal.SIG_IGN)"
    karox = (
        "import os, signal, subprocess, sys\n"
        "from karox6.cli_interrupts import run_async\n\n\n"
        "async def main():\n"
        "    os.kill(os.getpid(), signal.SIGINT)  # still ignored by KaroX itself\n"
        f"    print(subprocess.check_output([sys.executable, '-c', {child!r}], text=True))\n\n\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "run_async(main())\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", karox], capture_output=True, text=True, check=False
    )
    assert (done.returncode, done.stdout.strip()) == (0, "False"), done.stderr
