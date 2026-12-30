"""One odd reply, or another provider's ids, must not make a server refuse every later request."""

import json

import pytest

from karox6.core.messages import Message, ToolCall
from karox6.providers.anthropic import AnthropicProvider
from karox6.providers.base import ModelRequest, portable_calls
from karox6.providers.gemini import GeminiProvider
from karox6.providers.openai_chat import OpenAIChatProvider
from karox6.providers.openai_responses import OpenAIResponsesProvider


def step(*calls, text=""):
    """One reply with these (id, name, arguments) and the results in their order."""
    return [
        Message("assistant", text, tool_calls=[ToolCall(*call) for call in calls]),
        *(Message("tool", f"result {n}", tool_call_id=c[0]) for n, c in enumerate(calls)),
    ]


def request(*steps):
    return ModelRequest("m", "", [Message("user", "go"), *(m for s in steps for m in s)])


def claude(*steps):
    body = AnthropicProvider("https://api.anthropic.com", "k").build_body(request(*steps))
    blocks = [block for message in body["messages"] for block in message["content"]]
    return (
        [b for b in blocks if b["type"] == "tool_use"],
        [b["tool_use_id"] for b in blocks if b["type"] == "tool_result"],
    )


def test_claude_takes_the_ids_of_kimi():
    uses, results = claude(
        step(("functions.bash:0", "bash", "{}")),
        step(("functions_bash_0", "bash", "{}"), ("functions.bash:2", "bash", "{}")),
    )
    assert [u["id"] for u in uses] == results
    assert results == ["functions_bash_0", "functions_bash_0_2", "functions_bash_2"]


def test_claude_gets_no_id_twice_and_none_too_long():
    long = "x" * 90
    uses, results = claude(
        step(("call_0", "bash", "{}")),
        step(("call_0", "bash", "{}")),
        step((long, "bash", "{}"), (long, "bash", "{}"), ("", "bash", "{}")),
    )
    ids = [u["id"] for u in uses]
    assert ids == results
    assert len(set(ids)) == 5
    assert all(0 < len(i) <= 64 for i in ids)


def test_ids_stay_as_the_conversation_grows():
    first = [step(("call_0", "bash", "{}")), step(("call_0", "bash", "{}"))]
    before = claude(*first)[1]
    assert claude(*first, step(("call_0_2", "bash", "{}")))[1][:2] == before


def openai(*steps, base="https://api.moonshot.ai/v1"):
    body = OpenAIChatProvider(base, "k").build_body(request(*steps))
    return (
        [c for m in body["messages"] for c in m.get("tool_calls") or []],
        [m["tool_call_id"] for m in body["messages"] if m["role"] == "tool"],
    )


def test_a_server_gets_its_own_ids_back():
    calls, results = openai(
        step(("functions.bash:0", "bash", "{}")), step(("functions.bash:0", "bash", "{}"))
    )
    assert [c["id"] for c in calls] == results == ["functions.bash:0"] * 2


def test_two_calls_of_one_reply_with_the_same_id_are_told_apart():
    calls, results = openai(step(("dup", "read", "{}"), ("dup", "read", "{}")))
    assert [c["id"] for c in calls] == results == ["dup", "dup_2"]


def test_openai_takes_at_most_40_characters():
    calls, results = openai(step(("x" * 60, "read", "{}")), base="https://api.openai.com/v1")
    assert [c["id"] for c in calls] == results == ["x" * 40]


@pytest.mark.parametrize("broken", ['{"command": "ls', "[1]", "null", '"text"', "", "{}{}"])
def test_arguments_go_back_as_an_object(broken):
    calls, _ = openai(step(("a", "bash", broken)))
    assert calls[0]["function"]["arguments"] == "{}"
    body = OpenAIResponsesProvider("https://api.openai.com/v1", "k").build_body(
        request(step(("a", "bash", broken)))
    )
    sent = [i["arguments"] for i in body["input"] if i.get("type") == "function_call"]
    assert sent == ["{}"]


def test_good_arguments_go_back_letter_by_letter():
    raw = '{"command":  "echo \\u043f"}'
    assert openai(step(("a", "bash", raw)))[0][0]["function"]["arguments"] == raw


def test_a_tool_name_no_server_takes():
    history = step(("a", "functions.read", "{}"), ("b", "multi tool", "{}"))
    names = [c["function"]["name"] for c in openai(history)[0]]
    assert names == [u["name"] for u in claude(history)[0]] == ["functions_read", "multi_tool"]
    body = GeminiProvider("https://generativelanguage.googleapis.com", "k").build_body(
        request(history)
    )
    assert "functions.read" not in json.dumps(body)


def test_the_history_itself_is_not_changed():
    messages = request(step(("functions.bash:0", "a b", "{"))).messages
    before = json.dumps([m.to_dict() for m in messages])
    sent = portable_calls(messages)
    assert sent[0] is messages[0]
    assert json.dumps([m.to_dict() for m in messages]) == before
