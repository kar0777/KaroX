"""Saved conversations that were damaged: by a crash, a power cut, a full disk or an editor."""

import json
import random

import pytest

from karox6.core.messages import Message, ToolCall
from karox6.core.store import UNKNOWN_RESULT, SessionStore, recent_sessions


def saved(home):
    store = SessionStore(home, "a")
    store.append("meta", workspace=str(home))
    for k in range(12):
        store.message(Message("user", f"вопрос {k}"))
        calls = [ToolCall(id=f"c{k}_{i}", name="bash", arguments="{}") for i in range(k % 4)]
        store.message(Message("assistant", "", tool_calls=calls))
        for call in calls:
            store.message(Message("tool", "out\u2028", tool_call_id=call.id, name="bash"))
        store.append("usage", usage={"input_tokens": 5}, cost_usd=0.1)
    return store.path


def assert_an_api_takes_it(messages):
    waiting = []
    for message in messages:
        if message.role == "tool":
            assert message.tool_call_id in waiting
            waiting.remove(message.tool_call_id)
        else:
            assert not waiting
            waiting = [call.id for call in message.tool_calls]
    assert not waiting


def test_any_damage_leaves_a_conversation_that_goes_on(tmp_path):
    path = saved(tmp_path)
    good = path.read_bytes()
    for seed in range(200):
        r = random.Random(seed)
        data, lines = bytearray(good), good.split(b"\n")
        at = r.randrange(len(good))
        if seed % 4 == 0:
            data = data[:at]
        elif seed % 4 == 1:  # what a power cut leaves
            data[at : at + 4096] = bytes(len(data[at : at + 4096]))
        elif seed % 4 == 2:
            for _ in range(9):
                data[r.randrange(len(data))] = r.randrange(256)
        else:
            data = bytearray(b"\n".join(line for line in lines if r.random() > 0.1))
        path.write_bytes(data)
        assert_an_api_takes_it(SessionStore.load(tmp_path, "a").messages)
        recent_sessions(tmp_path)
        SessionStore(tmp_path, "a").message(Message("user", "next"))
        assert SessionStore.load(tmp_path, "a").messages[-1].content == "next"


@pytest.mark.parametrize(
    "line",
    [
        "5",
        "null",
        "[]",
        '{"kind": "message"}',
        '{"kind": "message", "message": {"role": "robot", "content": "x"}}',
        '{"kind": "message", "message": {"role": "assistant", "tool_calls": [{"id": "x"}]}}',
        '{"kind": "reset", "messages": null}',
        '{"kind": "usage", "usage": {"input_tokens": "many"}}',
    ],
)
def test_a_line_of_another_shape_is_left_out(tmp_path, line):
    path = saved(tmp_path)
    before = len(SessionStore.load(tmp_path, "a").messages)
    path.write_text(line + "\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    assert len(SessionStore.load(tmp_path, "a").messages) == before
    assert recent_sessions(tmp_path)[0][1] == "вопрос 0"


def test_a_result_without_its_call_goes_and_a_call_without_a_result_is_answered(tmp_path):
    store = SessionStore(tmp_path, "a")
    calls = [ToolCall(id="c1", name="bash", arguments="{}")]
    for message in (
        Message("user", "go"),
        Message("tool", "lost", tool_call_id="c0", name="bash"),
        Message("assistant", "", tool_calls=calls),
        Message("user", "and?"),
        Message("tool", "late", tool_call_id="c1", name="bash"),
    ):
        store.message(message)
    messages = SessionStore.load(tmp_path, "a").messages
    assert [m.role for m in messages] == ["user", "assistant", "tool", "user"]
    assert messages[2].content == UNKNOWN_RESULT
    assert json.loads(messages[1].tool_calls[0].arguments) == {}
