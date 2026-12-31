"""What a run does: replies, tool calls, approvals, limits."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shlex
import sys
from pathlib import Path

import pytest
from tests.scripted import ScriptedProvider, Turn
from tests.session_kit import RecordingTool, config, finish, results, run

from karox6 import cli_args, cli_session
from karox6.core.messages import Price, Usage
from karox6.core.session import Session
from karox6.core.store import UNKNOWN_RESULT, SessionStore
from karox6.providers.base import ProviderError
from karox6.tools.danger_call import DangerMatch


def test_final_text(tmp_path):
    provider = ScriptedProvider([Turn(text="done")])
    events = run(Session(config(tmp_path), provider))
    assert events[0].type == "run_started"
    assert events[-1].type == "run_finished"
    assert finish(events).status == "completed"
    assert finish(events).final_text == "done"
    assert len(provider.requests) == 1


def test_tool_round_trip(tmp_path):
    (tmp_path / "a.txt").write_text("hello")
    provider = ScriptedProvider([Turn(calls=[("read", {"file_path": "a.txt"})]), Turn(text="done")])
    session = Session(config(tmp_path), provider)
    assert finish(run(session)).status == "completed"
    assistant, tool = provider.requests[1].messages[-2:]
    assert assistant.tool_calls[0].id == tool.tool_call_id
    assert "hello" in tool.content


def test_parallel_and_sequential_order(tmp_path):
    trace = []
    tools = [RecordingTool("read", True, trace), RecordingTool("write", False, trace)]
    provider = ScriptedProvider(
        [
            Turn(
                calls=[
                    ("read", {"value": "a"}),
                    ("read", {"value": "b"}),
                    ("write", {"value": "c"}),
                    ("write", {"value": "d"}),
                ]
            ),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path), provider, tools=tools)
    assert finish(run(session)).status == "completed"
    assert trace[:2] == [("start", "a"), ("start", "b")]
    assert trace[4:] == [("start", "c"), ("end", "c"), ("start", "d"), ("end", "d")]
    assert [m.content for m in results(session)] == ["a", "b", "c", "d"]


@pytest.mark.parametrize("name", ["Read", "functions.read"])
def test_normalized_tool_name(tmp_path, name):
    (tmp_path / "a").write_text("hello")
    session = Session(
        config(tmp_path),
        ScriptedProvider([Turn(calls=[(name, {"file_path": "a"})]), Turn(text="done")]),
    )
    assert finish(run(session)).status == "completed"
    assert "hello" in results(session)[0].content


def test_unknown_tool(tmp_path):
    session = Session(
        config(tmp_path), ScriptedProvider([Turn(calls=[("missing", {})]), Turn(text="done")])
    )
    assert finish(run(session)).status == "completed"
    assert results(session)[0].is_error
    assert "Available tools" in results(session)[0].content


@pytest.mark.parametrize("args", ["{", {}])
def test_invalid_arguments(tmp_path, args):
    session = Session(
        config(tmp_path), ScriptedProvider([Turn(calls=[("read", args)]), Turn(text="done")])
    )
    assert finish(run(session)).status == "completed"
    assert results(session)[0].is_error
    assert any(
        s in results(session)[0].content.lower() for s in ("invalid arguments", "not valid json")
    )


def test_loop_notices(tmp_path):
    turns = [Turn(calls=[("read", {"file_path": "none"})]) for _ in range(8)] + [Turn(text="done")]
    session = Session(config(tmp_path), ScriptedProvider(turns))
    events = run(session)
    notices = [e for e in events if e.type == "notice"]
    assert len(notices) == 3
    assert all(e.kind == "loop_guard" for e in notices)
    assert notices[0].text.startswith("You are repeating")
    assert "consecutive_calls: 5" in notices[1].text
    assert "consecutive_calls: 8" in notices[2].text
    assert len([m for m in session.messages if m.meta.get("kind") == "loop_guard"]) == 3


def test_loop_hard_stop(tmp_path):
    session = Session(
        config(tmp_path, loop_hard_stop=4),
        ScriptedProvider([Turn(calls=[("read", {"file_path": "a"})]) for _ in range(4)]),
    )
    assert finish(run(session)).status == "loop"


def test_loop_resets(tmp_path):
    turns = [Turn(calls=[("read", {"file_path": x})]) for x in ["a", "a", "b", "a", "a"]] + [
        Turn(text="done")
    ]
    assert not [
        e for e in run(Session(config(tmp_path), ScriptedProvider(turns))) if e.type == "notice"
    ]


def test_step_limit(tmp_path):
    provider = ScriptedProvider([Turn(calls=[("read", {"file_path": "a"})]) for _ in range(2)])
    result = finish(run(Session(config(tmp_path, max_steps=2), provider)))
    assert result.status == "limit"
    assert "step limit" in result.reason


def test_time_limit(tmp_path):
    class SlowProvider(ScriptedProvider):
        async def complete(self, request, on_delta=None):
            await asyncio.sleep(1.2)
            return await super().complete(request, on_delta)

    assert (
        finish(
            run(Session(config(tmp_path, max_seconds=0.01), SlowProvider([Turn(text="done")])))
        ).status
        == "limit"
    )


def test_denied_command(tmp_path):
    session = Session(
        config(tmp_path),
        ScriptedProvider([Turn(calls=[("bash", {"command": "rm -rf /"})]), Turn(text="done")]),
    )
    events = run(session)
    assert any(e.type == "approval_requested" for e in events)
    assert any(e.type == "approval_resolved" and not e.approved for e in events)
    assert "Not executed" in results(session)[0].content


def test_approved_harmless_command(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "karox6.tools.shell.check_command", lambda *a, **kw: DangerMatch("test", "test", "test")
    )

    async def approve(_request):
        return True

    session = Session(
        config(tmp_path),
        ScriptedProvider([Turn(calls=[("bash", {"command": "echo safe"})]), Turn(text="done")]),
        approver=approve,
    )
    events = run(session)
    assert any(e.type == "approval_resolved" and e.approved for e in events)
    assert "safe" in results(session)[0].content


def test_cost(tmp_path):
    usage = Usage(input_tokens=1000, cached_tokens=200, output_tokens=500)
    result = finish(
        run(
            Session(
                config(tmp_path, price=Price(1.0, 2.0, 0.1)),
                ScriptedProvider([Turn(text="done", usage=usage)]),
            )
        )
    )
    assert result.cost_usd == pytest.approx((800 + 20 + 1000) / 1_000_000)


def test_read_grep_glob_batch(tmp_path):
    (tmp_path / "sample.txt").write_text("needle", encoding="utf-8")
    provider = ScriptedProvider(
        [
            Turn(
                calls=[
                    ("read", {"file_path": "sample.txt"}),
                    ("grep", {"pattern": "needle"}),
                    ("glob", {"pattern": "*.txt"}),
                ]
            ),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path), provider)
    assert finish(run(session)).status == "completed"
    assert [m.name for m in results(session)] == ["read", "grep", "glob"]
    assert all(not m.is_error for m in results(session))
    assert "needle" in results(session)[1].content
    assert "sample.txt" in results(session)[2].content


def test_step_limits_by_command(tmp_path):

    def built(*argv):
        args = cli_args.build_parser().parse_args([*argv, "--model", "m"])
        return cli_session.session_config(args, tmp_path, tmp_path / "home", stream_deltas=False)

    assert built("run", "t").max_steps is None
    assert built("mcp").max_steps is None
    assert built("chat").max_steps is None
    assert built("run", "t", "--max-steps", "0").max_steps is None
    assert built("run", "t", "--max-steps", "7").max_steps == 7
    assert built("run", "t", "--max-steps", "-1").max_steps is None


def test_cancel_mid_batch_keeps_finished_results(tmp_path):
    python = shlex.quote(sys.executable.replace("\\", "/"))
    slow = python + " -c " + shlex.quote("import time; time.sleep(30)")
    provider = ScriptedProvider(
        [
            Turn(
                calls=[
                    ("write", {"file_path": "done.txt", "content": "x"}),
                    ("bash", {"command": slow}),
                ]
            )
        ]
    )
    session = Session(config(tmp_path), provider)

    async def scenario():
        async def consume():
            async for _ in session.run("go"):
                pass

        task = asyncio.create_task(consume())
        for _ in range(100):
            await asyncio.sleep(0.1)
            if (tmp_path / "done.txt").exists():
                break
        await asyncio.sleep(0.3)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    tool_messages = [m for m in session.messages if m.role == "tool"]
    assert tool_messages[0].content.startswith("Created done.txt")
    loaded = SessionStore.load(session.store.home, session.session_id)
    loaded_tools = [m for m in loaded.messages if m.role == "tool"]
    assert loaded_tools[0].content.startswith("Created done.txt")
    # The slow command was killed mid-run: on resume its outcome is unknown.
    assert loaded_tools[1].content == UNKNOWN_RESULT


def test_events_carry_time_and_usage_carries_call_timing(tmp_path):
    from karox6.core import events as ev
    from karox6.core.messages import Message as Msg
    from karox6.providers.base import Delta, ModelResponse

    class SlowStream:
        name = "slow"
        calls = 0

        async def complete(self, request, on_delta=None):
            SlowStream.calls += 1
            if SlowStream.calls == 1:
                raise ProviderError("rate_limit", "busy", status=429, retry_after=0.05)
            await asyncio.sleep(0.05)
            if on_delta:
                on_delta(Delta("text", "do"))
            await asyncio.sleep(0.05)
            return ModelResponse(
                message=Msg("assistant", "done"),
                usage=Usage(input_tokens=10, output_tokens=2, requests=1),
                finish_reason="stop",
                model="slow",
            )

        async def aclose(self):
            return None

    session = Session(config(tmp_path), SlowStream())
    events = run(session)
    assert all("ts" in e.to_dict() for e in events)
    usage = next(e for e in events if isinstance(e, ev.UsageUpdate))
    assert usage.finish_reason == "stop"
    assert usage.retries == 1
    assert 0.04 <= usage.ttft_s < usage.latency_s <= usage.total_s
    assert usage.total_s >= usage.latency_s + 0.04  # the retry wait counts only in total


def test_in_a_chat_the_user_is_there(tmp_path):
    alone = Session(config(tmp_path), ScriptedProvider([])).system_prompt
    chat = Session(config(tmp_path, chat=True), ScriptedProvider([])).system_prompt
    assert "Nobody is available" in alone
    assert "Nobody is available" not in chat
    assert "change files only when they ask for a change" in chat
    own = Session(config(tmp_path, chat=True, system_prompt="Mine."), ScriptedProvider([]))
    assert own.system_prompt.startswith("Mine.\n")


@pytest.mark.parametrize("finish_reason", ["tool_calls", "length"])
def test_a_hook_that_ends_the_run_stops_the_other_calls_too(tmp_path, finish_reason):
    home = tmp_path / "home"
    home.mkdir()
    halt = json.dumps({"continue": False, "stopReason": "budget spent"}).replace('"', "'")
    script = tmp_path / "halt.py"
    script.write_text(f"import json\nprint(json.dumps({halt.replace('false', 'False')}))\n")
    command = f'"{Path(sys.executable).as_posix()}" "{script.as_posix()}"'
    entry = {"matcher": "write", "hooks": [{"type": "command", "command": command}]}
    (home / "hooks.json").write_text(json.dumps({"hooks": {"PostToolUse": [entry]}}))
    calls = [("write", {"file_path": f"{n}.txt", "content": n}) for n in ("one", "two")]
    provider = ScriptedProvider([Turn(calls=calls, finish_reason=finish_reason), Turn(text="on")])
    end = finish(run(Session(config(tmp_path, hooks=True), provider)))
    assert "budget spent" in end.reason
    assert len(provider.requests) == 1
    assert (tmp_path / "one.txt").exists()
    assert not (tmp_path / "two.txt").exists()
