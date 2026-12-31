"""What the command line prints, and how it ends."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest


def test_piped_output_is_utf8_and_never_raises() -> None:
    """A redirected stream in a legacy code page (Windows: cp1251) used to raise on an
    emoji from the model and end the run with exit code 2."""
    code = (
        "import sys; from karox6.cli import safe_streams; safe_streams(); "
        "print('\\U0001f44b привет'); print('\\U0001f44b ошибка', file=sys.stderr)"
    )
    env = {**os.environ, "PYTHONIOENCODING": "cp1251"}
    env.pop("PYTHONUTF8", None)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, env=env, check=True)
    assert out.stdout.decode("utf-8").strip() == "\U0001f44b привет"
    assert out.stderr.decode("utf-8").strip() == "\U0001f44b ошибка"


def test_without_safe_streams_the_legacy_code_page_raises() -> None:
    """Guards the test above: the failure it prevents is real."""
    code = "print('\\U0001f44b')"
    env = {**os.environ, "PYTHONIOENCODING": "cp1251"}
    env.pop("PYTHONUTF8", None)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, env=env, check=False)
    assert out.returncode != 0
    assert b"UnicodeEncodeError" in out.stderr


@pytest.mark.parametrize("signals", [1, 2])
def test_sigterm_or_ctrl_break_runs_the_cleanup_and_a_second_one_exits_at_once(
    signals: int,
) -> None:
    """SIGTERM on POSIX; on Windows CTRL_BREAK, which `karox mcp --supervise` sends to its
    server (Python's default for it ends the process without running `finally`)."""
    import signal
    import time

    code = (
        "import asyncio\n"
        "from karox6.cli import run_async\n"
        "async def main():\n"
        "    try:\n"
        "        print('ready', flush=True)\n"
        "        await asyncio.sleep(60)\n"
        "    finally:\n"
        "        print('cleaning', flush=True)\n"
        "        await asyncio.sleep(1 if CLEANUP_FAST else 60)\n"
        "        print('cleaned', flush=True)\n"
        "run_async(main())\n"
    ).replace("CLEANUP_FAST", str(signals == 1))
    windows = sys.platform == "win32"
    stop = signal.CTRL_BREAK_EVENT if windows else signal.SIGTERM
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        text=True,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        proc.send_signal(stop)
        assert proc.stdout.readline().strip() == "cleaning"
        if signals == 2:
            proc.send_signal(stop)
        started = time.monotonic()
        proc.wait(timeout=10)
        assert time.monotonic() - started < 5
        assert proc.returncode == 143
        rest = proc.stdout.read()
        assert ("cleaned" in rest) is (signals == 1)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_text_output_without_sse_prints_the_reply(capsys):
    from karox6.cli_output import TextRenderer
    from karox6.core import events as ev

    render = TextRenderer()
    render(ev.AssistantMessage(step=1, text="the answer"))
    render(ev.TextDelta("streamed"))
    render(ev.AssistantMessage(step=2, text="streamed"))
    assert capsys.readouterr().out == "the answer\nstreamed\n"


def test_a_failing_output_ends_the_run_and_does_not_hang(tmp_path):
    """``karox run ... | head``: the output broke while a command was starting."""
    code = """
import asyncio, sys
from karox6 import cli, cli_args, cli_output, cli_session
from tests.scripted import ScriptedProvider, Turn

class Provider(ScriptedProvider):
    async def aclose(self): pass

class Broken:
    def __call__(self, event):
        if event.type == "tool_started":
            raise BrokenPipeError("nobody reads")

async def no_mcp(args, home):
    return [], []

cli_session.provider = lambda args: Provider([Turn(calls=[("bash", {"command": "echo hi"})])])
cli_session.mcp_tools = no_mcp
cli_output.TextRenderer = Broken
args = cli_args.build_parser().parse_args(["run", "--model", "m", "--home", sys.argv[1], "--cwd", sys.argv[1], "x"])
try:
    asyncio.run(cli._run_async(args, "x"))
except BrokenPipeError:
    print("ended")
"""  # noqa: E501
    out = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.stdout.strip() == "ended", out.stderr
