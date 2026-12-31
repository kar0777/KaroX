"""A saved conversation goes on: records, open calls, the prompt cache."""

from __future__ import annotations

import asyncio
import json
import subprocess

import pytest
from tests.scripted import ScriptedProvider, Turn
from tests.session_kit import RecordingTool, calls, config, finish, run

from karox6.core.config import SessionConfig
from karox6.core.messages import Message, ToolCall, Usage
from karox6.core.session import Session
from karox6.core.store import UNKNOWN_RESULT, SessionStore, close_dangling_calls, resume_kwargs
from karox6.tools.base import ToolResult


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


def test_resume_keeps_records_with_unicode_line_separators(tmp_path):
    store = SessionStore(tmp_path, "20260101-000000-abcdef")
    store.message(Message("user", "a\u2028b\u2029c\x85d"))
    loaded = SessionStore.load(tmp_path, "20260101-000000-abcdef")
    assert [m.content for m in loaded.messages] == ["a\u2028b\u2029c\x85d"]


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


def test_open_calls_are_answered_before_what_came_later(tmp_path):
    session = Session(config(tmp_path), ScriptedProvider([Turn(text="ok")]))
    done = Message("tool", "done", tool_call_id="a", name="bash")
    note = Message("user", "files were restored", meta={"kind": "undo"})
    session.messages = [Message("user", "task"), calls("a", "b"), done, note]
    session._close_dangling_calls()
    assert [m.role for m in session.messages] == ["user", "assistant", "tool", "tool", "user"]
    assert session.messages[3].tool_call_id == "b"
    loaded = SessionStore.load(session.config.home, session.session_id).messages
    assert [m.tool_call_id for m in loaded] == [m.tool_call_id for m in session.messages]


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
