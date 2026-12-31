"""The chat protocol: requests, replies, usage."""

from __future__ import annotations

import json

import pytest
from tests.openai_chat_kit import call, chunk, request, run_response, sse

from karox6.core.messages import Message, ToolCall
from karox6.providers.base import ModelRequest, ProviderError, ToolSpec
from karox6.providers.openai_chat import OpenAIChatProvider


def test_body_shape():
    req = request()
    req.tools = [ToolSpec("read", "read file", {"type": "object"})]
    req.max_output_tokens = 42
    req.reasoning_effort = "high"
    req.extra_body = {"custom": 1}
    _, body = run_response(sse(chunk({"content": "ok"}, "stop")), req=req)
    assert body["messages"][0] == {"role": "system", "content": "system"}
    assert body["tools"][0]["function"]["name"] == "read"
    assert body["max_tokens"] == 42
    assert body["reasoning_effort"] == "high"
    assert body["stream_options"] == {"include_usage": True}
    assert body["custom"] == 1


def test_reasoning_effort_none_is_sent_on_the_wire():
    req = request()
    req.reasoning_effort = "none"
    _, body = run_response(sse(chunk({"content": "ok"}, "stop")), req=req)
    assert body["reasoning_effort"] == "none"


def test_wire_tool_calls_and_reasoning():
    req = request()
    req.messages += [
        Message(
            "assistant",
            tool_calls=[
                ToolCall("id", "read", "", {"extra_content": {"thought_signature": "sig"}})
            ],
            reasoning="thought",
        ),
        Message("tool", "result", tool_call_id="id"),
    ]
    _, body = run_response(sse(chunk({"content": "ok"}, "stop")), req=req)
    assistant, tool = body["messages"][-2:]
    assert assistant["content"] is None
    assert assistant["reasoning_content"] == "thought"
    assert assistant["tool_calls"][0]["function"]["arguments"] == "{}"
    assert assistant["tool_calls"][0]["extra_content"]["thought_signature"] == "sig"
    assert tool["tool_call_id"] == "id"


def test_text_deltas():
    deltas = []
    result, _ = run_response(
        sse(chunk({"content": "a"}), chunk({"content": "b"}, "stop")), callback=deltas.append
    )
    assert result.message.content == "ab"
    assert [d.text for d in deltas] == ["a", "b"]


def test_split_parallel_calls_and_signature():
    parts = [
        {
            "index": 0,
            "id": "a",
            "function": {"name": "read", "arguments": '{"p":'},
            "extra_content": {"thought_signature": "sig"},
        },
        {"index": 1, "id": "b", "function": {"name": "grep", "arguments": "{"}},
    ]
    end = [
        {"index": 1, "function": {"arguments": "}"}},
        {"index": 0, "function": {"arguments": "1}"}},
    ]
    result, _ = run_response(
        sse(chunk({"tool_calls": parts}), chunk({"tool_calls": end}, "tool_calls"))
    )
    assert [(c.id, c.name, c.arguments) for c in result.message.tool_calls] == [
        ("a", "read", '{"p":1}'),
        ("b", "grep", "{}"),
    ]
    assert result.message.tool_calls[0].extra["extra_content"]["thought_signature"] == "sig"
    assert result.finish_reason == "tool_calls"


@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
def test_reasoning_delta(field):
    deltas = []
    result, _ = run_response(
        sse(chunk({field: "think", "content": "ok"}, "stop")), callback=deltas.append
    )
    assert result.message.reasoning == "think"
    assert any(d.kind == "reasoning" and d.text == "think" for d in deltas)


@pytest.mark.parametrize(
    "usage", [{"prompt_tokens_details": {"cached_tokens": 4}}, {"prompt_cache_hit_tokens": 4}]
)
def test_usage(usage):
    usage.update(
        {
            "prompt_tokens": 10,
            "completion_tokens": 6,
            "completion_tokens_details": {"reasoning_tokens": 2},
        }
    )
    result, _ = run_response(sse(chunk({"content": "ok"}, "stop"), {"choices": [], "usage": usage}))
    assert (
        result.usage.input_tokens,
        result.usage.cached_tokens,
        result.usage.output_tokens,
        result.usage.reasoning_tokens,
    ) == (10, 4, 6, 2)


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_finish_reason(finish):
    result, _ = run_response(sse(chunk({"content": "ok"}, finish)))
    assert result.finish_reason == finish


@pytest.mark.parametrize(
    ("output", "finish"), [(100, "length"), (99, "tool_calls"), (101, "tool_calls")]
)
def test_reply_at_the_token_cap_is_a_cut(output, finish):
    """A router reported tool_calls for 32768-token replies whose arguments were cut."""
    req = request()
    req.max_output_tokens = 100
    call = {"index": 0, "id": "c1", "function": {"name": "bash", "arguments": '{"comm'}}
    usage = {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": output}}
    result, _ = run_response(sse(chunk({"tool_calls": [call]}, "tool_calls"), usage), req=req)
    assert result.finish_reason == finish


def test_missing_call_id():
    result, _ = run_response(
        sse(chunk({"tool_calls": [{"index": 0, "function": {"name": "read"}}]}, "tool_calls"))
    )
    assert result.message.tool_calls[0].id == "call_0"


def test_sse_comments_and_blanks():
    result, _ = run_response(": comment\n\n" + sse(chunk({"content": "ok"}, "stop")))
    assert result.message.content == "ok"


def test_empty_response():
    with pytest.raises(ProviderError) as exc:
        run_response(sse(chunk({}, "stop")))
    assert exc.value.code == "empty_response"


def test_nonstream():
    result, body = run_response(
        json.dumps({"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]}),
        stream=False,
    )
    assert result.message.content == "done"
    assert "stream" not in body


def test_reasoning_only_reply_has_string_content_on_the_wire():
    from karox6.providers.openai_chat import to_wire

    assert to_wire(Message("assistant", ""))["content"] == ""


def test_deepseek_effort_uses_the_documented_chat_toggle():
    req = request()
    req.model = "deepseek-chat"
    req.reasoning_effort = "none"
    body = OpenAIChatProvider("https://api.deepseek.com/v1").build_body(req)
    assert body["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in body

    req.reasoning_effort = "medium"
    body = OpenAIChatProvider("https://api.deepseek.com/v1").build_body(req)
    assert body["reasoning_effort"] == "high"
    assert body["thinking"] == {"type": "enabled"}


def test_a_configured_deepseek_override_is_not_remapped_by_the_adapter():
    req = request()
    req.model = "deepseek-chat"
    req.reasoning_effort = "medium"
    req.effort_is_canonical = True
    body = OpenAIChatProvider("https://api.deepseek.com/v1").build_body(req)
    assert body["reasoning_effort"] == "medium"


def test_openrouter_receives_the_reasoning_object():
    req = request()
    req.model = "acme/foo"
    req.reasoning_effort = "high"
    body = OpenAIChatProvider("https://openrouter.ai/api/v1").build_body(req)
    assert body["reasoning"] == {"effort": "high"}
    assert "reasoning_effort" not in body


def test_claude_is_cached_through_openrouter():
    """There Claude is cached only on request: without it every step paid for everything."""

    def body(url, model, **extra):
        asked = ModelRequest(model, "system", [Message("user", "hello")], **extra)
        return OpenAIChatProvider(url).build_body(asked)

    router = "https://openrouter.ai/api/v1"
    assert body(router, "anthropic/claude-sonnet-5.6")["cache_control"] == {"type": "ephemeral"}
    chat = body(router, "anthropic/claude-sonnet-5.6", pauses=True)
    assert chat["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert "cache_control" not in body(router, "deepseek/deepseek-v4.1-flash")
    assert "cache_control" not in body("https://gateway.test/v1", "claude-sonnet-5-6")


def test_older_openai_models_get_a_cache_key():
    def key(url, model):
        asked = ModelRequest(model, "", [Message("user", "hello")], cache_key="s1")
        return OpenAIChatProvider(url).build_body(asked).get("prompt_cache_key")

    openai = "https://api.openai.com/v1"
    assert [key(openai, m) for m in ("gpt-5", "gpt-5-mini", "gpt-5.5", "gpt-4.1")] == ["s1"] * 4
    assert key(openai, "gpt-5.6-sol") is key(openai, "gpt-6.2-sol") is None
    assert key("https://gateway.test/v1", "gpt-5") is None  # a server may refuse the field


def test_glm_is_asked_to_keep_its_earlier_thinking():
    def thinking(url, model="glm-5.3-flash", effort="high"):
        asked = ModelRequest(model, "", [Message("user", "hello")], reasoning_effort=effort)
        return OpenAIChatProvider(url).build_body(asked).get("thinking")

    zhipu = "https://api.z.ai/api/paas/v4"
    assert thinking(zhipu) == {"type": "enabled", "clear_thinking": False}
    assert thinking(zhipu, "glm-5.2", "none") == {"type": "disabled"}
    assert thinking("https://gateway.test/v1") is None


def test_a_server_that_does_not_stream_is_read_all_the_same():
    body = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]}
    json_type = {"content-type": "application/json; charset=utf-8"}
    result, sent = run_response(json.dumps(body), headers=json_type)
    assert (sent["stream"], result.message.content) == (True, "hi")
    with pytest.raises(ProviderError, match="busy") as exc:
        run_response('{"error": {"code": 429, "message": "busy"}}', headers=json_type)
    assert exc.value.code == "rate_limit"


def test_several_calls_that_all_have_the_number_0():
    whole = [call("read", '{"p": 1}', index=0, id="a"), call("read", '{"p": 2}', index=0, id="b")]
    parts = [
        call("grep", "", index=0, id="c"),
        call(None, '{"q":', index=0),
        call(None, " 3}", index=0),
    ]
    # the third call has the number of the second one's successor: its pieces stay together
    result, _ = run_response(sse(*whole, *parts, chunk({}, "tool_calls")))
    calls = [(c.id, c.name, c.arguments) for c in result.message.tool_calls]
    assert calls == [
        ("a", "read", '{"p": 1}'),
        ("b", "read", '{"p": 2}'),
        ("c", "grep", '{"q": 3}'),
    ]


def test_calls_without_a_number_and_arguments_that_are_an_object():
    chunks = [call("read", {"p": 1}, index=None, id="a"), call("read", {"p": 2}, id="b")]
    result, _ = run_response(sse(*chunks, chunk({}, "tool_calls")))
    assert [json.loads(c.arguments) for c in result.message.tool_calls] == [{"p": 1}, {"p": 2}]


def test_content_in_parts_and_a_refusal():
    thinking = {"type": "thinking", "thinking": [{"type": "text", "text": "hm"}]}
    parts = [chunk({"content": [thinking]}), chunk({"content": [{"type": "text", "text": "yes"}]})]
    result, _ = run_response(sse(*parts, chunk({}, "stop")))
    assert (result.message.reasoning, result.message.content) == ("hm", "yes")
    declined = chunk({"content": None, "refusal": "I can't help with that."})
    result, _ = run_response(sse(declined, chunk({}, "stop")))
    assert result.message.content == "I can't help with that."


def test_a_server_with_numbers_of_its_own_in_the_stream():
    for code, message, expected in (
        ("1261", "Prompt exceeds max length", "context_window"),
        ("1302", "too many requests", "server"),
        (429, "busy", "rate_limit"),
    ):
        with pytest.raises(ProviderError) as exc:
            run_response(sse({"error": {"code": code, "message": message}}))
        assert exc.value.code == expected
