import asyncio
import contextlib
import json
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from tests.scripted import ScriptedProvider, Turn

from karox6 import cli_args, cli_session
from karox6.context.compaction import COMPACTION_INSTRUCTION, checkpoint_message, split_for_summary
from karox6.core.config import SessionConfig
from karox6.core.events import RunFinished
from karox6.core.messages import Message, Price, ToolCall, Usage
from karox6.core.session import Session
from karox6.core.store import UNKNOWN_RESULT, SessionStore, close_dangling_calls, resume_kwargs
from karox6.providers.base import ProviderError
from karox6.providers.retry import RetryPolicy
from karox6.tools import baseline
from karox6.tools.base import ToolResult
from karox6.tools.danger_call import DangerMatch


def config(tmp_path, **kwargs):
    return SessionConfig(model="test", workspace=tmp_path, home=tmp_path / "home", **kwargs)


def run(session, prompt="task"):
    async def collect():
        return [event async for event in session.run(prompt)]

    return asyncio.run(collect())


def finish(events):
    assert isinstance(events[-1], RunFinished)
    return events[-1]


def results(session):
    return [m for m in session.messages if m.role == "tool"]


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


class RecordingTool:
    description = "record execution"
    parameters = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
    }

    def __init__(self, name, read_only, trace):
        self.name, self.read_only, self.trace = name, read_only, trace

    async def run(self, args, ctx):
        value = args["value"]
        self.trace.append(("start", value))
        await asyncio.sleep(0.02 if value != "a" else 0.04)
        self.trace.append(("end", value))
        return ToolResult(value)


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


@pytest.mark.parametrize(("count", "status"), [(1, "completed"), (4, "error")])
def test_truncation(tmp_path, count, status):
    provider = ScriptedProvider(
        [Turn(text="partial", finish_reason="length") for _ in range(count)] + [Turn(text="done")]
    )
    events = run(Session(config(tmp_path), provider))
    assert finish(events).status == status
    assert len([e for e in events if e.type == "notice" and e.kind == "truncated"]) == min(count, 3)


def test_an_all_thinking_cut_eases_effort_in_the_models_native_levels(tmp_path):
    provider = ScriptedProvider(
        [Turn(text="", reasoning="still thinking", finish_reason="length"), Turn(text="done")]
    )
    cfg = config(tmp_path, reasoning_effort="high")
    cfg.model = "deepseek-chat"
    events = run(Session(cfg, provider))
    assert finish(events).status == "completed"
    assert [r.reasoning_effort for r in provider.requests] == ["high", "low"]
    assert [r.effort_is_canonical for r in provider.requests] == [True, True]
    assert any(
        e.type == "notice" and e.kind == "effort" and "reasoning effort low" in e.text
        for e in events
    )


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


@pytest.mark.parametrize(
    ("code", "status", "event"), [("rate_limit", "completed", "retry"), ("auth", "error", "error")]
)
def test_provider_errors(tmp_path, code, status, event):
    provider = ScriptedProvider([Turn(error=ProviderError(code, "failed")), Turn(text="done")])
    events = run(Session(config(tmp_path, retry=RetryPolicy(initial_delay_s=0.001)), provider))
    assert finish(events).status == status
    assert any(e.type == event for e in events)


def test_empty_reply_is_answered_with_a_notice_not_a_resend(tmp_path):
    empty = ProviderError("empty_response", "the model returned no text and no tool calls")
    provider = ScriptedProvider([Turn(error=empty), Turn(text="done")])
    session = Session(config(tmp_path, retry=RetryPolicy(max_retries=0)), provider)
    events = run(session)
    assert finish(events).status == "completed"
    # the request after the empty reply differs from the one before it
    assert provider.requests[1].messages[-1].content.startswith("Your previous reply was empty")
    assert len(provider.requests[1].messages) == len(provider.requests[0].messages) + 1


def test_empty_replies_end_the_run_after_the_cap(tmp_path):
    empty = ProviderError("empty_response", "the model returned no text and no tool calls")
    provider = ScriptedProvider([Turn(error=empty) for _ in range(5)])
    events = run(Session(config(tmp_path, retry=RetryPolicy(max_retries=0)), provider))
    assert finish(events).status == "error"
    assert len(provider.requests) == 4  # the first reply and three notices


def test_persistence_resume(tmp_path):
    cfg = config(tmp_path)
    original = Session(cfg, ScriptedProvider([Turn(text="first")]))
    run(original, "old prompt")
    records = [
        json.loads(line) for line in original.store.path.read_text(encoding="utf-8").splitlines()
    ]
    assert {"meta", "message", "usage", "event"} <= {r["kind"] for r in records}
    loaded = SessionStore.load(cfg.home, original.session_id)
    provider = ScriptedProvider([Turn(text="second")])
    resumed = Session(
        cfg, provider, session_id=loaded.session_id, messages=loaded.messages, usage=loaded.usage
    )
    events = run(resumed, "new prompt")
    assert events[0].resumed
    assert [m.content for m in provider.requests[0].messages] == [
        "old prompt",
        "first",
        "new prompt",
    ]


def test_dangling_calls_are_answered_and_finished_results_kept():
    messages = [
        Message("user", "task"),
        Message("assistant", tool_calls=[ToolCall("a", "edit", "{}"), ToolCall("b", "read", "{}")]),
        Message("tool", "Edited x.py", tool_call_id="a"),
    ]
    closed = close_dangling_calls(messages)
    assert closed[:3] == messages
    assert closed[3].tool_call_id == "b"
    # Loaded after a hard stop: the call may have run, so "cancelled" would be a guess.
    assert closed[3].content == UNKNOWN_RESULT
    assert close_dangling_calls(closed) == closed


def test_dangling_calls_are_answered_in_every_turn_not_only_the_last():
    # Resumed once (repair kept in memory only), then more turns were appended.
    messages = [
        Message("user", "task"),
        Message("assistant", tool_calls=[ToolCall("a", "bash", "{}"), ToolCall("b", "bash", "{}")]),
        Message("tool", "ok", tool_call_id="a"),
        Message("user", "continue"),
        Message("assistant", tool_calls=[ToolCall("c", "read", "{}")]),
        Message("tool", "text", tool_call_id="c"),
    ]
    closed = close_dangling_calls(messages)
    assert [m.tool_call_id for m in closed] == [None, None, "a", "b", None, None, "c"]
    assert closed[3].content == UNKNOWN_RESULT
    assert close_dangling_calls(closed) == closed


@pytest.mark.parametrize(
    ("mode", "expected"), [("turn", [None, "new"]), ("none", [None, None]), ("all", ["old", "new"])]
)
def test_reasoning_replay(tmp_path, mode, expected):
    messages = [
        Message("user", "old task"),
        Message("assistant", "old", reasoning="old"),
        Message("user", "new task"),
        Message("assistant", "new", reasoning="new"),
        Message("user", "notice", meta={"kind": "loop_guard"}),
    ]
    session = Session(
        config(tmp_path, replay_reasoning=mode), ScriptedProvider([]), messages=messages
    )
    assert [
        m.reasoning for m in session.requests.build().messages if m.role == "assistant"
    ] == expected


def test_compaction_prune_and_summary(tmp_path):
    call = ToolCall("id", "read", "{}")
    messages = [
        Message("user", "original"),
        Message("assistant", tool_calls=[call]),
        Message("tool", "x" * 20000, tool_call_id="id"),
    ] + [Message("assistant", "tail" * 100) for _ in range(7)]
    provider = ScriptedProvider([Turn(text="checkpoint"), Turn(text="done")])
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    (tmp_path / "changed.txt").write_text("changed", encoding="utf-8")
    session.files.record_write(tmp_path / "changed.txt")
    events = run(session, "continue")
    assert [e.mode for e in events if e.type == "compacted"] == ["prune", "summary"]
    assert provider.requests[0].messages[-1].content == COMPACTION_INSTRUCTION
    assert any(m.meta.get("pruned") for m in provider.requests[0].messages)
    assert session.messages[0].content == "original"
    checkpoint = session.messages[1]
    assert checkpoint.meta["kind"] == "compaction"
    assert "<compacted-summary>" in checkpoint.content
    assert "Files changed in the workspace" in checkpoint.content
    assert "changed.txt" in checkpoint.content


def test_compaction_keeps_tool_pair():
    pair = [
        Message("assistant", tool_calls=[ToolCall("id", "read", "{}")]),
        Message("tool", "result", tool_call_id="id"),
    ]
    head, tail = split_for_summary([Message("user", "task"), *pair], retain_tokens=8)
    assert (pair[0] in head and pair[1] in head) or (pair[0] in tail and pair[1] in tail)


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


def test_files_changed_write_edit(tmp_path):
    provider = ScriptedProvider(
        [
            Turn(
                calls=[
                    ("write", {"file_path": "a.txt", "content": "old"}),
                    ("edit", {"file_path": "a.txt", "old_string": "old", "new_string": "new"}),
                ]
            ),
            Turn(text="done"),
        ]
    )
    result = finish(run(Session(config(tmp_path), provider)))
    assert "a.txt" in result.files_changed
    assert (tmp_path / "a.txt").read_text() == "new"


def test_each_run_reports_its_own_files_and_usage(tmp_path):
    provider = ScriptedProvider(
        [
            Turn(calls=[("write", {"file_path": "a.txt", "content": "one"})]),
            Turn(text="done"),
            Turn(text="nothing to change"),
            Turn(calls=[("edit", {"file_path": "a.txt", "old_string": "one", "new_string": "2"})]),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path), provider)
    first = finish(run(session))
    assert first.run_files == ["a.txt"]
    assert first.run_usage == first.usage
    second = finish(run(session))
    assert second.files_changed == ["a.txt"]  # the session's list
    assert second.run_files == []  # this run changed nothing
    assert second.run_usage["requests"] == 1 < second.usage["requests"]
    assert second.run_cost_usd is None  # no price configured
    third = finish(run(session))  # the same file changed again: this run's change too
    assert third.run_files == ["a.txt"]


def test_files_changed_shell_git(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git unavailable")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    python = shlex.quote(sys.executable.replace("\\", "/"))
    command = (
        python
        + " -c "
        + shlex.quote("from pathlib import Path; Path('created.txt').write_text('hi')")
    )
    session = Session(
        config(tmp_path),
        ScriptedProvider([Turn(calls=[("bash", {"command": command})]), Turn(text="done")]),
    )
    assert "created.txt" in finish(run(session)).files_changed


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


def test_finish_writes_snapshot_and_ignores_own_home(tmp_path):
    provider = ScriptedProvider(
        [Turn(calls=[("write", {"file_path": "pkg/a.txt", "content": "new"})]), Turn(text="ok")]
    )
    session = Session(config(tmp_path), provider)
    result = finish(run(session))
    assert result.files_changed == ["pkg/a.txt"]
    manifest = json.loads(
        (session.store.dir / "submissions" / "01" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["status"] == "completed"
    assert list(manifest["files"]) == ["pkg/a.txt"]
    copied = session.store.dir / "submissions" / "01" / "files" / "pkg" / "a.txt"
    assert copied.read_text(encoding="utf-8") == "new"


def test_snapshot_can_be_disabled(tmp_path):
    session = Session(
        config(tmp_path, snapshot_on_finish=False), ScriptedProvider([Turn(text="ok")])
    )
    finish(run(session))
    assert not (session.store.dir / "submissions").exists()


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


def test_context_limit_caps_the_model_window(tmp_path):
    cfg = config(tmp_path, context_window=1_048_576)
    assert cfg.effective_window() == 400_000
    assert cfg.compaction_threshold() == 320_000
    assert config(tmp_path, context_window=1_048_576, context_limit=200_000).effective_window() == (
        200_000
    )
    assert config(tmp_path, context_window=64_000).effective_window() == 64_000


def test_context_overflow_compacts_and_retries_once(tmp_path):
    call = ToolCall("id", "read", "{}")
    messages = [
        Message("user", "original"),
        Message("assistant", tool_calls=[call]),
        Message("tool", "x" * 20000, tool_call_id="id"),
    ] + [Message("assistant", "tail" * 100) for _ in range(7)]
    overflow = ProviderError("context_window", "maximum context length exceeded", status=400)
    provider = ScriptedProvider([Turn(error=overflow), Turn(text="checkpoint"), Turn(text="done")])
    session = Session(config(tmp_path), provider, messages=messages)
    events = run(session, "continue")
    finished = next(e for e in events if isinstance(e, RunFinished))
    assert finished.status == "completed"
    assert finished.final_text == "done"
    assert "prune" in [e.mode for e in events if e.type == "compacted"]
    assert provider.requests[1].messages[-1].content == COMPACTION_INSTRUCTION
    assert any(m.meta.get("kind") == "compaction" for m in session.messages)


def test_context_overflow_twice_ends_the_run(tmp_path):
    overflow = ProviderError("context_window", "too long", status=400)
    messages = [Message("user", "original"), Message("tool", "y" * 20000, tool_call_id="z")]
    provider = ScriptedProvider(
        [Turn(error=overflow), Turn(text="checkpoint"), Turn(error=overflow)]
    )
    session = Session(config(tmp_path), provider, messages=messages)
    events = run(session, "continue")
    finished = next(e for e in events if isinstance(e, RunFinished))
    assert finished.status == "error"
    assert "context_window" in finished.reason


def test_compaction_respects_the_run_time_limit(tmp_path):
    class SlowSummary(ScriptedProvider):
        async def complete(self, request, on_delta=None):
            if request.messages[-1].content == COMPACTION_INSTRUCTION:
                await asyncio.sleep(30)
            return await ScriptedProvider.complete(self, request, on_delta)

    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    provider = SlowSummary([Turn(text="checkpoint"), Turn(text="done")])
    session = Session(
        config(tmp_path, compact_at_tokens=100, max_seconds=1.5), provider, messages=messages
    )
    events = run(session, "continue")
    finished = next(e for e in events if isinstance(e, RunFinished))
    assert finished.elapsed_s < 10
    assert not any(m.meta.get("kind") == "compaction" for m in session.messages)


def test_truncation_limit_counts_consecutive_replies(tmp_path):
    cut = Turn(text="partial", finish_reason="length")
    ok = Turn(calls=[("glob", {"pattern": "*.none"})])
    provider = ScriptedProvider([cut, cut, ok, cut, cut, ok, Turn(text="done")])
    events = run(Session(config(tmp_path), provider))
    finished = next(e for e in events if isinstance(e, RunFinished))
    assert finished.status == "completed"
    assert finished.final_text == "done"


def test_compaction_retries_without_tools_after_a_tool_call(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    provider = ScriptedProvider(
        [Turn(calls=[("glob", {"pattern": "*"})]), Turn(text="checkpoint"), Turn(text="done")]
    )
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    run(session, "continue")
    assert provider.requests[0].tools
    assert provider.requests[1].tools == []
    assert any(m.meta.get("kind") == "compaction" for m in session.messages)


def test_context_estimate_counts_a_reply_once(tmp_path):
    reply = Turn(text="a" * 35, calls=[("glob", {"pattern": "*.none"})])
    provider = ScriptedProvider([reply, Turn(text="done")])
    session = Session(config(tmp_path), provider)
    seen = []
    original = session.context.keep_below_threshold

    async def spy(emit):
        seen.append((session.context.input_tokens, session.context.chars_since))
        await original(emit)

    session.context.keep_below_threshold = spy
    run(session)
    args = len(json.dumps({"pattern": "*.none"}))
    result = next(m for m in session.messages if m.role == "tool")
    assert seen[1][1] == 35 + args + len(result.content)


def test_unknown_model_window_uses_the_user_limit(tmp_path):
    assert config(tmp_path).effective_window() == 400_000
    assert config(tmp_path, context_limit=0).effective_window() == 400_000
    assert config(tmp_path, context_window=64_000, context_limit=0).effective_window() == 64_000


def test_context_overflow_without_summary_drops_the_head(tmp_path):
    overflow = ProviderError("context_window", "too long", status=400)
    messages = [Message("user", "original")] + [
        Message("assistant", f"step {i} " + "x" * 4000) for i in range(40)
    ]
    # main call overflows, the summary call overflows too, the retried step succeeds
    provider = ScriptedProvider([Turn(error=overflow), Turn(error=overflow), Turn(text="done")])
    session = Session(config(tmp_path), provider, messages=messages)
    before = session.context_tokens()
    events = run(session, "continue")
    finished = next(e for e in events if isinstance(e, RunFinished))
    assert finished.status == "completed"
    assert "drop" in [e.mode for e in events if e.type == "compacted"]
    assert session.messages[0].content == "original"
    assert "No summary" in session.messages[1].content
    assert session.config.context_window is None  # the configured value is untouched
    assert session.context.learned_window is not None
    assert session.context.learned_window < before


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


def test_planned_compaction_that_overflows_is_recovered(tmp_path):
    overflow = ProviderError("context_window", "too long", status=400)
    messages = [Message("user", "original")] + [
        Message("assistant", f"step {i} " + "x" * 400) for i in range(9)
    ]
    # summary overflows, the bounded retry of the summary overflows too, the step works
    provider = ScriptedProvider([Turn(error=overflow), Turn(error=overflow), Turn(text="done")])
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    events = run(session, "continue")
    assert next(e for e in events if isinstance(e, RunFinished)).status == "completed"
    assert "drop" in [e.mode for e in events if e.type == "compacted"]


def test_overflow_keeps_every_user_instruction(tmp_path):
    overflow = ProviderError("context_window", "too long", status=400)
    messages = [Message("user", "original task")]
    for i in range(30):
        messages.append(Message("assistant", f"step {i} " + "x" * 4000))
        if i == 3:
            messages.append(Message("user", "do not touch setup.py"))
    provider = ScriptedProvider([Turn(error=overflow), Turn(text="checkpoint"), Turn(text="ok")])
    session = Session(config(tmp_path), provider, messages=messages)
    run(session, "continue")
    users = [m.content for m in session.messages if m.role == "user" and not m.meta.get("kind")]
    assert users[:2] == ["original task", "do not touch setup.py"]


def test_small_window_still_compacts_below_its_size(tmp_path):
    cfg = config(tmp_path, context_window=6_000)
    assert cfg.compaction_threshold() == 3_000
    assert cfg.compaction_threshold(learned=4_000) == 2_000


def test_a_checkpoint_the_model_wrapped_in_the_tags_itself_has_them_once():
    text = checkpoint_message("<compacted-summary>\n\n## Goal\n</compacted-summary>", []).content
    assert "<compacted-summary>\n## Goal\n</compacted-summary>\n" in text
    assert text.count("compacted-summary>") == 2


def test_compaction_ignores_a_preamble_before_a_tool_call(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    provider = ScriptedProvider(
        [
            Turn(text="Let me check the file first.", calls=[("glob", {"pattern": "*"})]),
            Turn(text="checkpoint"),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    run(session, "continue")
    assert provider.requests[1].tools == []
    summary = next(m for m in session.messages if m.meta.get("kind") == "compaction")
    assert "checkpoint" in summary.content
    assert "Let me check" not in summary.content


def test_compaction_rejects_a_summary_cut_at_the_limit(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    provider = ScriptedProvider(
        [
            Turn(text="partial summ", finish_reason="length"),
            Turn(text="checkpoint"),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    run(session, "continue")
    summary = next(m for m in session.messages if m.meta.get("kind") == "compaction")
    assert "partial summ" not in summary.content


def test_content_filter_stop_is_not_a_completed_run(tmp_path):
    provider = ScriptedProvider([Turn(text="I will now", finish_reason="content_filter")])
    events = run(Session(config(tmp_path), provider))
    assert finish(events).status == "error"


def test_resume_keeps_records_with_unicode_line_separators(tmp_path):
    store = SessionStore(tmp_path, "20260101-000000-abcdef")
    store.message(Message("user", "a\u2028b\u2029c\x85d"))
    loaded = SessionStore.load(tmp_path, "20260101-000000-abcdef")
    assert [m.content for m in loaded.messages] == ["a\u2028b\u2029c\x85d"]


def test_split_keeps_the_newest_step_even_when_it_is_over_budget():
    messages = [
        Message("user", "task"),
        Message("assistant", "a"),
        Message("assistant", "", tool_calls=[ToolCall("c1", "read", "{}")]),
        Message("tool", "x" * 50_000, tool_call_id="c1"),
    ]
    head, tail = split_for_summary(messages, retain_tokens=10)
    assert [m.role for m in tail] == ["assistant", "tool"]
    assert head == messages[:2]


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


def test_summary_keeps_every_user_requirement_verbatim(tmp_path):
    later = Message("user", "Do not change the public API; support Python 3.12.")
    messages = (
        [Message("user", "original")]
        + [Message("assistant", "x" * 400) for _ in range(4)]
        + [later]
        + [Message("assistant", "y" * 400) for _ in range(5)]
    )
    provider = ScriptedProvider([Turn(text="checkpoint that forgets it"), Turn(text="done")])
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    run(session, "continue")
    assert any(m.meta.get("kind") == "compaction" for m in session.messages)
    contents = [m.content for m in session.messages if m.role == "user"]
    assert "original" in contents
    assert later.content in contents


def test_a_failed_summary_shrinks_without_the_model(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    provider = ScriptedProvider(
        [
            Turn(text="", reasoning="r" * 50, finish_reason="length"),
            Turn(text="", reasoning="r" * 50, finish_reason="length"),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    events = run(session, "continue")
    assert finish(events).status == "completed"
    assert len(provider.requests) == 3  # two summary tries, then the task: no third try
    assert any(m.meta.get("kind") == "compaction" for m in session.messages)
    assert session.messages[0].content == "original"


def test_an_empty_reply_to_the_checkpoint_request_does_not_end_the_run(tmp_path):
    """evo3, d6_w1: two of eight runs stopped at 200k tokens, one on code that did not build."""

    def empty():
        return Turn(error=ProviderError("empty_response", "the model returned nothing"))

    def session_with(turns):
        messages = [Message("user", "original")]
        messages += [Message("assistant", "x" * 400) for _ in range(9)]
        settings = config(tmp_path, compact_at_tokens=100, retry=RetryPolicy(max_retries=0))
        return Session(settings, ScriptedProvider(turns), messages=messages)

    second_try = session_with([empty(), Turn(text="checkpoint"), Turn(text="done")])
    assert finish(run(second_try, "continue")).status == "completed"
    assert second_try.provider.requests[1].tools == []
    assert any("checkpoint" in m.content for m in second_try.messages)
    never = session_with([empty(), empty(), Turn(text="done")])
    assert finish(run(never, "continue")).status == "completed"
    assert never.messages[0].content == "original"
    assert any(m.meta.get("kind") == "compaction" for m in never.messages)


def test_an_empty_refused_reply_ends_the_run_and_is_not_kept(tmp_path):
    session = Session(
        config(tmp_path), ScriptedProvider([Turn(text="", finish_reason="content_filter")])
    )
    done = finish(run(session))
    assert done.status == "error"
    assert "content_filter" in done.reason
    assert not [m for m in session.messages if m.role == "assistant"]


def test_only_the_newest_pictures_are_resent(tmp_path):
    from karox6.core import pictures

    ws = tmp_path / "ws"
    ws.mkdir()
    session = Session(
        SessionConfig(model="gpt-5", workspace=ws, home=tmp_path / "h"),
        ScriptedProvider([Turn(text="ok")]),
    )

    def add_shot(n: int) -> None:
        picture = tmp_path / f"shot{n}.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\n" + bytes([n]))
        call = ToolCall(id=f"c{n}", name="page_screenshot", arguments="{}")
        session.messages.append(Message("assistant", "", tool_calls=[call]))
        session.messages.append(
            Message(
                "tool",
                f"shot {n}",
                tool_call_id=f"c{n}",
                name="page_screenshot",
                images=[{"path": str(picture), "media_type": "image/png"}],
            )
        )

    def sent() -> list[str]:
        request = session.requests.build()
        return [i["path"].rsplit("shot", 1)[1] for m in request.messages for i in m.images]

    session.messages.append(Message("user", "build it"))
    for n in range(pictures.MAX_LIVE_PICTURES):
        add_shot(n)
    assert len(sent()) == pictures.MAX_LIVE_PICTURES  # all, up to the limit
    add_shot(98)
    after_trim = sent()
    assert len(after_trim) == pictures.KEEP_PICTURES
    assert after_trim[-1] == "98.png"
    add_shot(99)
    assert sent()[:-1] == after_trim  # the prefix stays put until the next trim
    notes = [m.content for m in session.requests.build().messages if "not resent" in m.content]
    assert notes  # the model is told an older picture was left out
    assert sum(len(m.images) for m in session.messages) == pictures.MAX_LIVE_PICTURES + 2


@pytest.mark.parametrize(
    ("name", "offered"),
    [
        ("index.js", False),
        ("pyproject.toml", True),
        ("sdk/python/pkg/sums_test.py", True),  # tests deep in a project of many languages
        ("tools/build.py", False),
    ],
)
def test_final_check_is_offered_only_where_pytest_is(tmp_path, name, offered):
    ws = tmp_path / "ws"
    (ws / name).parent.mkdir(parents=True)
    (ws / name).write_text("")
    for args in (["init", "-q"], ["add", "."]):
        subprocess.run(["git", *args], cwd=ws, check=True, capture_output=True)
    session = Session(config(ws, final_check=True), ScriptedProvider([]))
    assert ("final_check" in {t.name for t in session.tools}) is offered
    assert ("call final_check once" in session.system_prompt) is offered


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


def test_in_a_chat_the_user_is_there(tmp_path):
    alone = Session(config(tmp_path), ScriptedProvider([])).system_prompt
    chat = Session(config(tmp_path, chat=True), ScriptedProvider([])).system_prompt
    assert "Nobody is available" in alone
    assert "Nobody is available" not in chat
    assert "change files only when they ask for a change" in chat
    own = Session(config(tmp_path, chat=True, system_prompt="Mine."), ScriptedProvider([]))
    assert own.system_prompt.startswith("Mine.\n")


def test_switching_models_forgets_what_the_old_one_taught(tmp_path):
    session = Session(
        SessionConfig(model="m", workspace=tmp_path, home=tmp_path / "home"),
        ScriptedProvider([]),
        messages=[
            Message("user", "task"),
            Message(
                "assistant",
                "",
                tool_calls=[ToolCall("c1", "glob", "{}", extra={"thought_signature": "s"})],
                extra={"thinking_blocks": ["signed"]},
            ),
        ],
    )
    session.context.learned_window = 1000
    session.forget_model_state(provider_changed=False)
    assert session.context.learned_window is None
    assert session.messages[1].extra  # same provider: signatures stay
    session.forget_model_state(provider_changed=True)
    assert session.messages[1].extra == {}
    assert session.messages[1].tool_calls[0].extra == {}
    assert [m.role for m in session.messages] == ["user", "assistant"]  # history stays


def test_a_line_torn_by_a_crash_costs_only_itself(tmp_path):
    store = SessionStore(tmp_path, "s1")
    store.message(Message("user", "first"))
    with store.path.open("ab") as fh:
        fh.write('{"kind": "message", "message": {"content": "при'.encode()[:-1])
    again = SessionStore(tmp_path, "s1")  # resumed: goes on in the same file
    again.message(Message("user", "second"))
    loaded = SessionStore.load(tmp_path, "s1")
    assert [m.content for m in loaded.messages] == ["first", "second"]


def _calls(*ids):
    return Message("assistant", "", tool_calls=[ToolCall(i, "bash", "{}") for i in ids])


def test_open_calls_are_answered_before_what_came_later(tmp_path):
    session = Session(config(tmp_path), ScriptedProvider([Turn(text="ok")]))
    done = Message("tool", "done", tool_call_id="a", name="bash")
    note = Message("user", "files were restored", meta={"kind": "undo"})
    session.messages = [Message("user", "task"), _calls("a", "b"), done, note]
    session._close_dangling_calls()
    assert [m.role for m in session.messages] == ["user", "assistant", "tool", "tool", "user"]
    assert session.messages[3].tool_call_id == "b"
    loaded = SessionStore.load(session.config.home, session.session_id).messages
    assert [m.tool_call_id for m in loaded] == [m.tool_call_id for m in session.messages]


def test_nothing_is_summarized_when_nothing_would_go(tmp_path):
    provider = ScriptedProvider([Turn(text="a summary")])
    session = Session(config(tmp_path), provider)
    result = Message("tool", "x" * 900, tool_call_id="a", name="bash")
    before = [Message("user", "task"), _calls("a"), result]
    session.messages = list(before)

    async def go():
        assert not await session.context.summarize(1000, lambda e: None, retain_tokens=10)
        assert not await session.context.drop_head(1000, lambda e: None, retain_tokens=10)

    asyncio.run(go())
    assert session.messages == before
    assert provider.requests == []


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


def test_compact_at_does_not_exceed_what_the_model_takes():
    big = SessionConfig(model="m", workspace=Path(), home=Path(), compact_at_tokens=200_000)
    assert big.compaction_threshold(32_000) < 32_000
    assert big.compaction_threshold(1_000_000) == 200_000


class _WithStandIn(ScriptedProvider):
    """Has a second model for what the first one declines, and none for the second."""

    @staticmethod
    def stand_in(model):
        return {"claude-sonnet-5-6": "claude-sonnet-5-5"}.get(model)


def test_a_declined_request_goes_on_with_the_stand_in_model(tmp_path):
    """Sonnet 5.6 declined a harmless DNA task at the first request and the run ended."""
    declined = Turn(finish_reason="content_filter")
    provider = _WithStandIn([declined, Turn(calls=[("bash", {"command": "echo 1"})]), Turn("done")])
    session = Session(config(tmp_path), provider)
    session.config.model = "claude-sonnet-5-6"
    events = run(session)
    assert finish(events).status == "completed"
    assert finish(events).final_text == "done"
    asked = [(r.model, r.reasoning_effort) for r in provider.requests]
    # stays there, at the effort the first model would have used (its own default is high)
    assert asked == [("claude-sonnet-5-6", None)] + [("claude-sonnet-5-5", "medium")] * 2
    said = [e.text for e in events if e.type == "notice" and e.kind == "stand_in"]
    assert len(said) == 1
    assert "claude-sonnet-5-5" in said[0]
    # the declined reply is not kept: an empty turn would be refused by the API
    assert [m.role for m in session.messages] == ["user", "assistant", "tool", "assistant"]
    session.config.model = "another"  # /model: the user's choice counts again
    assert session.requests.build().model == "another"


def test_a_request_every_model_declines_ends_the_run(tmp_path):
    provider = _WithStandIn([Turn(finish_reason="content_filter")] * 5)
    session = Session(config(tmp_path), provider)
    session.config.model = "claude-sonnet-5-6"
    events = run(session)
    assert finish(events).status == "error"
    assert "content_filter" in finish(events).reason
    assert len(provider.requests) == 2


def test_a_resumed_conversation_keeps_its_system_prompt(tmp_path):
    """The number of changed files in it is another one after any work: the provider's cache
    of the whole conversation was lost with every resume."""
    work = tmp_path / "work"
    work.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "a@b.c"], ["config", "user.name", "a"]):
        subprocess.run(["git", *args], cwd=work, check=True)
    cfg = SessionConfig(model="m", workspace=work, home=tmp_path / "home")

    first = Session(cfg, ScriptedProvider([Turn(text="done")]))
    run(first)
    (work / "new.py").write_text("x = 1\n")
    provider = ScriptedProvider([Turn(text="more")])
    again = Session(cfg, provider, **resume_kwargs(cfg.home, first.session_id))
    run(again, "go on")
    assert provider.requests[0].system == first.system_prompt

    assert Session(cfg, ScriptedProvider([])).system_prompt != first.system_prompt
    fork = Session(cfg, ScriptedProvider([]))
    fork.take_history(first.messages, first.usage, 0.0, first.session_id)
    assert fork.system_prompt == first.system_prompt

    (work / "AGENTS.md").write_text("Use tabs.\n")  # a real change is taken up
    other = Session(cfg, ScriptedProvider([]), **resume_kwargs(cfg.home, first.session_id))
    assert "Use tabs." in other.system_prompt


def test_only_a_chat_asks_for_the_longer_cache(tmp_path):
    for chat in (True, False):
        provider = ScriptedProvider([Turn(text="done")])
        session = Session(config(tmp_path, chat=chat), provider)
        run(session)
        assert provider.requests[0].pauses is chat
        assert provider.requests[0].cache_key == session.session_id


def test_a_new_message_only_adds_to_the_conversation(tmp_path):
    """What was sent stays as it was: a changed start is no longer in the provider's cache,
    and DeepSeek, GLM and Kimi want the thinking of every earlier turn back."""
    turns = [Turn(calls=[("bash", {"command": "echo hi"})]), Turn(text="one"), Turn(text="two")]
    provider = ScriptedProvider(turns)
    session = Session(config(tmp_path, chat=True), provider)
    run(session, "first")
    for message in session.messages:
        if message.role == "assistant":
            message.reasoning = "because"
    before = [m.to_dict() for m in session.requests.build().messages]
    run(session, "second")
    after = [m.to_dict() for m in provider.requests[-1].messages]
    assert after[: len(before)] == before
    assert len(after) == len(before) + 1


@pytest.mark.parametrize(("cached", "asked"), [(900, 2), (0, 1)])
def test_a_long_command_keeps_the_prompt_cache_alive(tmp_path, monkeypatch, cached, asked):
    from karox6.core import requests as module

    class Caching(ScriptedProvider):
        kept: list = []

        async def keep_warm(self, request):
            self.kept.append(request)
            return Usage(input_tokens=1000, cached_tokens=cached, requests=1)

    class Slow(RecordingTool):
        async def run(self, args, ctx):
            await asyncio.sleep(0.5)
            return ToolResult("done")

    monkeypatch.setattr(module, "WARM_EVERY_S", 0.1)
    monkeypatch.setattr(module, "MAX_WARM", 2)
    Caching.kept = []
    provider = Caching([Turn(calls=[("slow", {"value": "x"})]), Turn(text="done")])
    session = Session(config(tmp_path), provider, tools=[Slow("slow", False, [])])
    done = finish(run(session))
    assert done.status == "completed"
    assert len(provider.kept) == asked
    assert provider.kept[0].messages == provider.requests[0].messages
    assert session.requests.warmer is None
    assert done.usage["cached_tokens"] == cached * asked


def test_a_change_of_provider_is_saved(tmp_path):
    """The old provider's own data must not come back when the chat is resumed."""
    session = Session(config(tmp_path), ScriptedProvider([Turn(text="done")]))
    run(session)
    session.messages[-1].extra = {"anthropic_thinking": [{"type": "thinking"}]}
    session.store.reset(session.messages)
    session.forget_model_state(provider_changed=True)
    saved = resume_kwargs(tmp_path / "home", session.session_id)["messages"]
    assert [m.extra for m in saved] == [{} for _ in saved]


def test_a_checkpoint_after_an_overflow_is_asked_for_from_a_user_message(tmp_path):
    """Claude and Gemini refuse a conversation whose first message is a reply."""
    calls = [ToolCall(id="c", name="read", arguments="{}")]
    history = [Message("user", "task")]
    for _ in range(12):
        history += [
            Message("assistant", "x" * 4000, tool_calls=calls),
            Message("tool", "ok", tool_call_id="c", name="read"),
        ]
    overflow = ProviderError("context_window", "too long", status=400)
    provider = ScriptedProvider([Turn(error=overflow), Turn(text="checkpoint"), Turn(text="done")])
    session = Session(config(tmp_path), provider, messages=history)
    assert finish(run(session, "go on")).status == "completed"
    asked = provider.requests[1].messages
    assert COMPACTION_INSTRUCTION in asked[-1].content
    assert len(asked) < len(history)
    assert asked[0].role == "user"
    assert not any("left out" in m.content for m in session.messages)


def test_calls_of_a_filtered_reply_are_not_run(tmp_path):
    turn = Turn(
        calls=[("write", {"file_path": "a", "content": "b"})], finish_reason="content_filter"
    )
    session = Session(config(tmp_path), ScriptedProvider([turn]))
    assert finish(run(session)).status == "error"
    assert not (tmp_path / "a").exists()
    assert len(results(session)) == 1  # the call has its answer: the chat can go on


def test_an_empty_reply_is_counted(tmp_path):
    class Empty:
        name = "empty"

        async def complete(self, request, on_delta=None):
            raise ProviderError("empty_response", "nothing", usage=Usage(10, output_tokens=20))

    cfg = config(tmp_path, retry=RetryPolicy(max_retries=1))
    session = Session(cfg, Empty())
    run(session)
    assert session.usage.requests >= 2
    assert session.usage.output_tokens == 20 * session.usage.requests


def test_an_id_used_twice_gets_both_results(tmp_path):
    session = Session(config(tmp_path), ScriptedProvider([]))
    calls = [ToolCall(id="c", name="bash", arguments="{}") for _ in range(2)]
    session.append(Message("assistant", "", tool_calls=calls))
    session.append(Message("tool", "ran", tool_call_id="c", name="bash"))
    session._close_dangling_calls()
    session._close_dangling_calls()
    assert len(results(session)) == 2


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


def test_a_repeated_reply_of_several_calls_is_stopped(tmp_path):
    both = [("read", {"file_path": "a"}), ("read", {"file_path": "b"})]
    session = Session(
        config(tmp_path, loop_hard_stop=4), ScriptedProvider([Turn(calls=both) for _ in range(9)])
    )
    events = run(session)
    assert finish(events).status == "loop"
    assert finish(events).steps == 4
    # the same call twice, written with and without a space by turns
    turns = []
    for _ in range(9):
        turns.append(Turn(calls=[("read", '{"file_path":"a"}'), ("read", '{"file_path":"a"}')]))
        turns.append(Turn(calls=[("read", '{"file_path":"a"}'), ("read", '{"file_path": "a"}')]))
    session = Session(config(tmp_path, loop_hard_stop=4), ScriptedProvider(turns))
    assert finish(run(session)).status == "loop"


def test_no_second_try_for_a_checkpoint_after_the_budget(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    costly = Usage(input_tokens=1_000_000)
    provider = ScriptedProvider([Turn(text="cut", finish_reason="length", usage=costly)] * 3)
    session = Session(
        config(tmp_path, compact_at_tokens=100, max_cost_usd=0.5, price=Price(1.0, 1.0, 1.0)),
        provider,
        messages=messages,
    )
    assert finish(run(session, "continue")).status == "limit"
    assert len(provider.requests) == 1


def test_a_task_over_the_threshold_is_not_summarized_at_every_step(tmp_path):
    messages = [Message("user", "a very long task " * 400)]
    messages += [Message("assistant", "x" * 400) for _ in range(9)]
    steps = [Turn(calls=[("glob", {"pattern": f"*.{i}"})]) for i in range(6)]
    provider = ScriptedProvider([Turn(text="checkpoint"), *steps, Turn(text="done")])
    session = Session(config(tmp_path, compact_at_tokens=1_000), provider, messages=messages)
    events = run(session, "continue")
    assert finish(events).status == "completed"
    asked = [r for r in provider.requests if r.messages[-1].content == COMPACTION_INSTRUCTION]
    assert len(asked) == 1


def test_a_cost_limit_reached_by_the_checkpoint_ends_the_run(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    costly = Usage(input_tokens=1_000_000)
    provider = ScriptedProvider([Turn(text="checkpoint", usage=costly), Turn(text="done")])
    session = Session(
        config(tmp_path, compact_at_tokens=100, max_cost_usd=0.5, price=Price(1.0, 1.0, 1.0)),
        provider,
        messages=messages,
    )
    assert finish(run(session, "continue")).status == "limit"
    assert len(provider.requests) == 1


def test_a_checkpoint_refused_for_its_pictures_is_asked_without_them(tmp_path):
    picture = tmp_path / "p.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 50)
    shown = [{"path": str(picture), "media_type": "image/png"}]
    messages = [Message("user", "original"), Message("user", "look", images=shown)]
    messages += [Message("assistant", "x" * 400) for _ in range(9)]
    refused = ProviderError("bad_request", "this model does not support image input", status=400)
    provider = ScriptedProvider([Turn(error=refused), Turn(text="checkpoint"), Turn(text="done")])
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    assert finish(run(session, "continue")).status == "completed"
    assert not any(m.images for m in provider.requests[1].messages)


def test_an_empty_checkpoint_reply_is_counted(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    empty = ProviderError("empty_response", "nothing", usage=Usage(input_tokens=1_000_000))
    provider = ScriptedProvider([Turn(error=empty)] * 9)
    session = Session(
        config(
            tmp_path,
            compact_at_tokens=100,
            max_cost_usd=0.5,
            price=Price(1.0, 1.0, 1.0),
            retry=RetryPolicy(max_retries=0),
        ),
        provider,
        messages=messages,
    )
    assert finish(run(session, "continue")).status == "limit"
    assert len(provider.requests) == 1
