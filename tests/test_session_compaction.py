"""When a conversation is made shorter, and what happens on an overflow."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from tests.scripted import ScriptedProvider, Turn
from tests.session_kit import calls, config, finish, run

from karox6.context.compaction import COMPACTION_INSTRUCTION, split_for_summary
from karox6.core.config import SessionConfig
from karox6.core.events import RunFinished
from karox6.core.messages import Message, ToolCall
from karox6.core.session import Session
from karox6.providers.base import ProviderError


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


def test_nothing_is_summarized_when_nothing_would_go(tmp_path):
    provider = ScriptedProvider([Turn(text="a summary")])
    session = Session(config(tmp_path), provider)
    result = Message("tool", "x" * 900, tool_call_id="a", name="bash")
    before = [Message("user", "task"), calls("a"), result]
    session.messages = list(before)

    async def go():
        assert not await session.context.summarize(1000, lambda e: None, retain_tokens=10)
        assert not await session.context.drop_head(1000, lambda e: None, retain_tokens=10)

    asyncio.run(go())
    assert session.messages == before
    assert provider.requests == []


def test_compact_at_does_not_exceed_what_the_model_takes():
    big = SessionConfig(model="m", workspace=Path(), home=Path(), compact_at_tokens=200_000)
    assert big.compaction_threshold(32_000) < 32_000
    assert big.compaction_threshold(1_000_000) == 200_000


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
