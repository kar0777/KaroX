"""What runs beside the agent: background commands, snapshots, tools that close with the run."""

from __future__ import annotations

import asyncio
import contextlib
import shlex
import subprocess
import sys
import threading
import time

import pytest
from tests.scripted import ScriptedProvider, Turn
from tests.session_kit import RecordingTool, config, finish, results, run

from karox6.core.session import Session
from karox6.tools import baseline


def _job_and_wait(code):
    """A command for the background, and one that lasts until the first says it is over:
    how long that takes on a busy PC is not guessed."""
    python = shlex.quote(sys.executable.replace("\\", "/"))
    wait = (
        "import os, time\nend = time.time() + 60\n"
        "while not os.path.exists('over.txt') and time.time() < end: time.sleep(0.1)\n"
        "time.sleep(1)"
    )
    job = f"{python} -c {shlex.quote(code)}; echo over > over.txt"
    return job, f"{python} -c {shlex.quote(wait)}"


def test_background_finish_notice(tmp_path):
    sleep, wait = _job_and_wait("import time; time.sleep(0.3)")
    provider = ScriptedProvider(
        [
            Turn(calls=[("bash", {"command": sleep, "run_in_background": True})]),
            Turn(calls=[("bash", {"command": wait})]),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path), provider)
    assert finish(run(session)).status == "completed"
    assert "[background job 1 finished" in results(session)[-1].content


def test_background_finish_notice_carries_the_unread_output(tmp_path):
    short, wait = _job_and_wait("import time; time.sleep(0.3); print('FAILED x')")
    provider = ScriptedProvider(
        [
            Turn(calls=[("bash", {"command": short, "run_in_background": True})]),
            Turn(calls=[("bash", {"command": wait})]),
            Turn(calls=[("job_output", {"job_id": "1"})]),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path), provider)
    assert finish(run(session)).status == "completed"
    notice = results(session)[1].content
    assert "exited with code 0" in notice
    assert "Unread output:\nFAILED x" in notice
    assert "FAILED x" not in results(session)[2].content  # already shown, not repeated


def test_background_finish_notice_tail_keeps_the_full_log(tmp_path):
    code = "import time; time.sleep(0.3); [print('line', i) for i in range(2000)]"
    loud, wait = _job_and_wait(code)
    provider = ScriptedProvider(
        [
            Turn(calls=[("bash", {"command": loud, "run_in_background": True})]),
            Turn(calls=[("bash", {"command": wait})]),
            Turn(calls=[("job_output", {"job_id": "1"})]),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path), provider)
    assert finish(run(session)).status == "completed"
    notice = results(session)[1].content
    assert "line 1999" in notice
    assert "job_output returns all of them" in notice
    assert "line 0\n" in results(session)[2].content


@pytest.mark.parametrize("limit", [30.0, 0.1])
def test_the_snapshot_is_taken_beside_the_first_request(tmp_path, monkeypatch, limit):
    """In a large repository it takes long: nobody waits for it but the first change."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("a = 1\n")
    (ws / "test_a.py").write_text("")
    names = ["-c", "user.email=t@t", "-c", "user.name=t"]
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "base"]):
        subprocess.run(["git", *names, *args], cwd=ws, check=True, capture_output=True)
    real = baseline.Stop.run
    asked, order = threading.Event(), []

    def slow(self, command, root):
        if "ls-files" in command:  # as long as the model has not been asked, or for good
            while not self.stopped and (limit < 1 or not asked.is_set()):
                time.sleep(0.01)
            order.append("stopped" if self.stopped else "listed")
        return real(self, command, root)

    monkeypatch.setattr(baseline.Stop, "run", slow)
    monkeypatch.setattr(baseline, "WAIT_S", limit)
    write = ("write", {"file_path": str(ws / "b.py"), "content": "b = 1\n"})
    provider = ScriptedProvider([Turn(calls=[write]), Turn("done")])
    session = Session(config(ws, final_check=True), provider)

    async def talk():
        async for event in session.run("add b"):
            if event.type == "usage":
                asked.set()

    asyncio.run(talk())
    assert (ws / "b.py").exists()
    original = session.original
    if limit < 1:
        assert "listed" not in order  # stopped there, or in a git command before it
        assert original is None  # and the session went on without it
    else:
        assert order == ["listed"]
        assert original is not None
        assert "b.py" not in original.untracked


def test_a_turn_without_changes_leaves_no_snapshot_running(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "test_a.py").write_text("")
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=ws, check=True, capture_output=True)
    session = Session(config(ws, final_check=True), ScriptedProvider([Turn("hi")]))
    run(session)
    assert session.snapshotting is None
    assert session.loop.broad_runs is None  # the next turn records it


def test_a_run_stopped_in_a_hook_keeps_what_the_tool_did(tmp_path):
    session = Session(
        config(tmp_path),
        ScriptedProvider([Turn(calls=[("write", {"file_path": "a", "content": "b"})])]),
    )
    in_hook = asyncio.Event()

    async def slow_hook(*_args):
        in_hook.set()
        await asyncio.sleep(60)

    session.gate.after_tool = slow_hook

    async def go():
        async def collect():
            async for _event in session.run("task"):
                pass

        task = asyncio.create_task(collect())
        await asyncio.wait_for(in_hook.wait(), 20)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert (tmp_path / "a").read_text() == "b"
    assert "Created" in results(session)[0].content or "Wrote" in results(session)[0].content


def test_the_end_of_a_run_closes_what_its_tools_opened(tmp_path):
    closed = []

    class Holder(RecordingTool):
        async def close(self):
            closed.append(1)

    tool = Holder.__new__(Holder)
    tool.name, tool.read_only = "holder", True
    tool.description, tool.parameters = "", {"type": "object", "properties": {}}
    run(Session(config(tmp_path), ScriptedProvider([Turn(text="x")]), extra_tools=[tool]))
    assert closed == [1]
