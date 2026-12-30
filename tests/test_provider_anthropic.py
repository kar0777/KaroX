import asyncio
import json

import httpx
import pytest

from karox6.core.messages import Message, Price, ToolCall, Usage
from karox6.providers.anthropic import AnthropicProvider
from karox6.providers.base import ModelRequest, ProviderError, ToolSpec


def run(events, status=200, headers=None, request=None, body=None):
    captured = {}

    def handler(req):
        captured["body"] = json.loads(req.content)
        captured["url"] = str(req.url)
        captured["headers"] = dict(req.headers)
        if status != 200:
            text = body or ("prompt is too long" if status == 400 else "error")
            return httpx.Response(status, text=text, headers=headers)
        data = "".join("data: " + json.dumps(e) + "\n\n" for e in events)
        return httpx.Response(200, text=data, headers={"content-type": "text/event-stream"})

    async def invoke():
        provider = AnthropicProvider("https://example.test", "key")
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            return await provider.complete(
                request or ModelRequest("model", "system", [Message("user", "hello")])
            )
        finally:
            await provider.aclose()

    return asyncio.run(invoke()), captured


@pytest.mark.parametrize(
    ("status", "code"),
    [(429, "rate_limit"), (500, "server"), (400, "context_window"), (401, "auth")],
)
def test_errors(status, code):
    with pytest.raises(ProviderError) as exc:
        run([], status, {"retry-after": "3"})
    assert exc.value.code == code
    if status == 429:
        assert exc.value.retry_after == 3


def test_empty():
    with pytest.raises(ProviderError) as exc:
        run(END)
    assert exc.value.code == "empty_response"


def test_truncated():
    with pytest.raises(ProviderError) as exc:
        run([])
    assert exc.value.code == "transport"


def test_text():
    result, captured = run(TEXT + END)
    assert result.message.content == "hello"
    assert result.finish_reason == "stop"
    assert captured["body"]


def test_length():
    result, _ = run(LENGTH)
    assert result.finish_reason == "length"


def test_tools():
    result, _ = run(TOOL + TOOL_END)
    assert result.message.tool_calls[0].name == "lookup"
    assert json.loads(result.message.tool_calls[0].arguments) == {"x": 1}
    assert result.finish_reason == "tool_calls"


def test_reasoning():
    result, _ = run(REASONING + TEXT + END)
    assert result.message.reasoning == "think"


def test_usage():
    result, _ = run(TEXT + USAGE_END)
    assert result.usage.input_tokens == 10
    assert result.usage.cached_tokens == 2
    assert result.usage.output_tokens == 5


def test_body():
    request = ModelRequest(
        "model",
        "system",
        [
            Message("user", "hello"),
            Message("assistant", "", tool_calls=[ToolCall("id", "lookup", '{"x":1}')]),
            Message("tool", "ok", tool_call_id="id", name="lookup"),
        ],
        tools=[ToolSpec("lookup", "find", {"type": "object"})],
        reasoning_effort="low",
    )
    _, captured = run(TEXT + END, request=request)
    body = captured["body"]
    assert "tools" in body
    assert "system" in json.dumps(body)
    assert "lookup" in json.dumps(body)
    assert "ok" in json.dumps(body)


END = [{"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, {"type": "message_stop"}]
TEXT = [
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello"}},
]
LENGTH = [
    {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}},
    {"type": "message_stop"},
]
TOOL = [
    {
        "type": "content_block_start",
        "index": 0,
        "content_block": {"type": "tool_use", "id": "id", "name": "lookup", "input": {}},
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "input_json_delta", "partial_json": '{"x":'},
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "input_json_delta", "partial_json": "1}"},
    },
]
TOOL_END = [
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
    {"type": "message_stop"},
]
REASONING = [
    {
        "type": "content_block_start",
        "index": 1,
        "content_block": {"type": "thinking", "thinking": "", "signature": ""},
    },
    {
        "type": "content_block_delta",
        "index": 1,
        "delta": {"type": "thinking_delta", "thinking": "think"},
    },
]
USAGE_END = [
    {
        "type": "message_start",
        "message": {"usage": {"input_tokens": 8, "cache_read_input_tokens": 2}},
    },
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
    {"type": "message_stop"},
]


def test_writing_to_the_cache_costs_a_quarter_more():
    start = {"input_tokens": 10, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 400}
    result, _ = run([{"type": "message_start", "message": {"usage": start}}, *TEXT, *END])
    usage = result.usage
    assert (usage.input_tokens, usage.cached_tokens, usage.written_tokens) == (610, 200, 400)
    usage.output_tokens = 1000
    # 10 fresh and 400 written at 1.25 of the input price, 200 read, 1,000 out
    dollars = (10 * 0.10 + 400 * 0.125 + 200 * 0.01 + 1000 * 0.50) / 1e6
    assert Price(0.10, 0.50, 0.01).cost(usage) == pytest.approx(dollars)
    total = Usage()
    total.add(usage)
    assert Usage.from_dict(total.to_dict()) == total


def test_thinking_roundtrip_and_merge():
    events = [
        *REASONING,
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "signature_delta", "signature": "sig"},
        },
        *TEXT,
        *END,
    ]
    result, _ = run(events)
    request = ModelRequest(
        "model",
        "s",
        [
            Message("user", "one"),
            Message("user", "two"),
            result.message,
            Message("tool", "ok", tool_call_id="id"),
        ],
    )
    _, captured = run(TEXT + END, request=request)
    messages = captured["body"]["messages"]
    assert len(messages) == 3
    assert len(messages[0]["content"]) == 2
    assert messages[1]["content"][0]["signature"] == "sig"
    assert messages[2]["content"][0]["type"] == "tool_result"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        ({"type": "overloaded_error", "message": "Overloaded"}, "server"),
        ({"type": "api_error", "message": "Internal server error"}, "server"),
        (
            {"type": "rate_limit_error", "message": "This request would exceed the rate limit"},
            "rate_limit",
        ),
        ({"type": "authentication_error", "message": "invalid x-api-key"}, "auth"),
        ({"type": "permission_error", "message": "Your API key may not use this model"}, "auth"),
        ({"type": "not_found_error", "message": "model: claude-nope"}, "bad_request"),
        (
            {
                "type": "invalid_request_error",
                "message": "prompt is too long: 213000 tokens > 200000",
            },
            "context_window",
        ),
        (
            {"type": "invalid_request_error", "message": "messages.0: content must be non-empty"},
            "bad_request",
        ),
    ],
)
def test_an_error_inside_the_stream_keeps_its_kind_and_message(error, code):
    with pytest.raises(ProviderError) as exc:
        run([*TEXT, {"type": "error", "error": error}])
    assert exc.value.code == code
    assert error["message"] in str(exc.value)


def test_input_plus_max_tokens_over_the_window_is_a_context_overflow():
    # The refusal an agent meets first: the conversation still fits, the reply's room does not.
    message = (
        "input length and `max_tokens` exceed context limit: 196280 + 21333 > 200000, "
        "decrease input length or `max_tokens` and try again"
    )
    error = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    with pytest.raises(ProviderError) as exc:
        run([], 400, body=json.dumps(error))
    assert exc.value.code == "context_window"


def test_a_refusal_is_not_the_final_answer():
    stop = {"type": "message_delta", "delta": {"stop_reason": "refusal"}}
    result, _ = run([*TEXT, stop, {"type": "message_stop"}])
    assert result.finish_reason == "content_filter"


def test_a_reply_stopped_by_the_context_window_asks_for_a_smaller_conversation():
    stop = {"type": "message_delta", "delta": {"stop_reason": "model_context_window_exceeded"}}
    with pytest.raises(ProviderError) as exc:
        run([*TEXT, stop, {"type": "message_stop"}])
    assert exc.value.code == "context_window"


def test_an_empty_refusal_reports_the_refusal_instead_of_retrying_as_empty():
    stop = {"type": "message_delta", "delta": {"stop_reason": "refusal"}}
    result, _ = run([stop, {"type": "message_stop"}])
    assert result.finish_reason == "content_filter"


def test_an_assistant_turn_without_content_is_not_sent():
    request = ModelRequest(
        "model",
        "system",
        [Message("user", "hello"), Message("assistant", ""), Message("user", "again")],
    )
    _, captured = run([*TEXT, *END], request=request)
    roles = [m["role"] for m in captured["body"]["messages"]]
    assert roles == ["user"]  # both user turns merged; no empty assistant message
    assert all(m["content"] for m in captured["body"]["messages"])


def test_reading_stops_at_done_even_if_the_connection_stays_open():
    class OpenAfterDone(httpx.AsyncByteStream):
        async def __aiter__(self):
            body = "".join("data: " + json.dumps(e) + "\n\n" for e in [*TEXT, *END])
            yield (body + "data: [DONE]\n\n").encode()
            await asyncio.sleep(30)

    async def invoke():
        provider = AnthropicProvider("https://example.test", "key")
        provider._client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, stream=OpenAfterDone()))
        )
        try:
            return await asyncio.wait_for(
                provider.complete(ModelRequest("model", "system", [Message("user", "hi")])), 5
            )
        finally:
            await provider.aclose()

    assert asyncio.run(invoke()).message.content


@pytest.mark.parametrize(
    ("model", "adaptive"),
    [
        ("claude-haiku-5-5", True),
        ("claude-sonnet-4-6", True),
        ("claude-opus-4-7-20260101", True),
        ("claude-opus-5", True),
        ("claude-fable-5-2", True),
        ("anthropic/claude-sonnet-5.5", True),
        ("claude-sonnet-4-5-20250929", False),
        ("claude-haiku-4-5", False),
        ("claude-3-7-sonnet-latest", False),
        ("some-other-model", False),
    ],
)
def test_effort_uses_adaptive_thinking_on_models_that_reject_a_budget(model, adaptive):
    from karox6.providers.anthropic import adaptive_thinking

    assert adaptive_thinking(model) is adaptive
    request = ModelRequest(model, "", [Message("user", "hi")], reasoning_effort="medium")
    body = AnthropicProvider("https://example.test", "key").build_body(request)
    if adaptive:
        assert body["thinking"]["type"] == "adaptive"
        assert body["output_config"] == {"effort": "medium"}
    else:
        assert body["thinking"] == {"type": "enabled", "budget_tokens": 8192}
        assert "output_config" not in body
    plain = ModelRequest(model, "", [Message("user", "hi")])
    sent = AnthropicProvider("https://example.test", "key").build_body(plain)
    assert sent.get("thinking", {}).get("type", "adaptive") == "adaptive"  # the default stays


def test_newer_models_get_room_to_think_and_write():
    """They answer with up to 128K tokens. At 32,000 Haiku 5.5 was cut while it was still
    planning a large page, in both runs: half of the time went into that step."""
    provider = AnthropicProvider("https://example.test", "key")
    for model, limit in (("claude-haiku-5-5", 64_000), ("claude-haiku-4-5", 32_000)):
        request = ModelRequest(model, "", [Message("user", "hi")])
        assert provider.build_body(request)["max_tokens"] == limit
        request = ModelRequest(model, "", [Message("user", "hi")], max_output_tokens=5_000)
        assert provider.build_body(request)["max_tokens"] == 5_000


def test_xhigh_falls_back_to_high_on_4_6():
    for model, sent in (("claude-sonnet-4-6", "high"), ("claude-opus-4-7", "xhigh")):
        request = ModelRequest(model, "", [Message("user", "hi")], reasoning_effort="xhigh")
        body = AnthropicProvider("https://example.test", "key").build_body(request)
        assert body["output_config"] == {"effort": sent}


def test_none_disables_thinking_only_where_the_model_allows_it():
    provider = AnthropicProvider("https://example.test", "key")
    request = ModelRequest("claude-opus-5", "", [Message("user", "hi")], reasoning_effort="none")
    body = provider.build_body(request)
    assert body["thinking"] == {"type": "disabled"}
    assert "output_config" not in body

    request = ModelRequest(
        "claude-sonnet-5.5", "", [Message("user", "hi")], reasoning_effort="none"
    )
    body = provider.build_body(request)
    assert body["thinking"]["type"] == "adaptive"
    assert body["output_config"] == {"effort": "low"}


@pytest.mark.parametrize(
    ("effort", "budget"),
    [
        ("minimal", 1024),
        ("low", 2048),
        ("medium", 8192),
        ("high", 16384),
        ("xhigh", 32768),
        ("max", 65536),
    ],
)
def test_claude_4_5_efforts_keep_the_budget_wire_format(effort, budget):
    request = ModelRequest(
        "claude-sonnet-4-5", "", [Message("user", "hi")], reasoning_effort=effort
    )
    body = AnthropicProvider("https://example.test", "key").build_body(request)
    assert body["thinking"] == {"type": "enabled", "budget_tokens": budget}
    assert body["max_tokens"] >= budget + 8192
    assert "output_config" not in body


def test_dotted_and_free_claude_4_5_ids_keep_the_budget_levels():
    for model in ("claude-sonnet-4.5", "anthropic/claude-sonnet-4.5:free"):
        request = ModelRequest(model, "", [Message("user", "hi")], reasoning_effort="xhigh")
        body = AnthropicProvider("https://example.test", "key").build_body(request)
        assert body["thinking"] == {"type": "enabled", "budget_tokens": 32768}
        assert "output_config" not in body


def test_thinking_cut_before_its_signature_is_not_sent_back():
    """The API refuses a thinking block without a valid signature, and with it the notice
    that asks the model to go on after the cut."""
    events = [
        {"type": "message_start", "message": {"model": "m", "usage": {"input_tokens": 1}}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": "", "signature": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "so far"},
        },
        {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {}},
        {"type": "message_stop"},
    ]
    response, _ = run(events)
    assert response.finish_reason == "length"
    assert response.message.reasoning == "so far"
    assert "anthropic_thinking" not in response.message.extra


@pytest.mark.parametrize("arguments", ["null", "[1]", "42", '"text"', "{broken"])
def test_arguments_that_are_no_object_are_sent_back_as_an_empty_one(arguments):
    call = ToolCall("c1", "read", arguments)
    request = ModelRequest("m", "", [Message("user", "x"), Message("assistant", "", [call])])
    body = AnthropicProvider("https://example.test").build_body(request)
    assert body["messages"][1]["content"][0]["input"] == {}


def test_reading_stops_at_the_last_event_even_if_the_connection_stays_open():
    events = [
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hi"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {}},
        {"type": "message_stop"},
    ]

    class Stays(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield "".join("data: " + json.dumps(e) + "\n\n" for e in events).encode()
            await asyncio.sleep(60)

    async def invoke():
        provider = AnthropicProvider("https://example.test", "key", stream_idle_s=5)
        headers = {"content-type": "text/event-stream"}
        reply = httpx.Response(200, stream=Stays(), headers=headers)
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: reply))
        try:
            request = ModelRequest("model", "system", [Message("user", "hello")])
            return await asyncio.wait_for(provider.complete(request), 2)
        finally:
            await provider.aclose()

    assert asyncio.run(invoke()).message.content == "hi"


@pytest.mark.parametrize(
    ("model", "checked"),
    [
        ("claude-sonnet-5-6", True),
        ("claude-opus-5-6", True),
        ("anthropic/claude-sonnet-5.5", True),
        ("claude-haiku-5-5", True),
        ("claude-fable-5-2", True),
        ("claude-opus-6", True),
        ("claude-fable-5", False),
        ("claude-opus-5", False),
        ("claude-sonnet-4-6", False),
        ("own-model", False),
    ],
)
def test_reasoning_from_before_a_shortened_history_is_dropped_not_refused(model, checked):
    request = ModelRequest(model, "system", [Message("user", "hi")])
    _, sent = run([*TEXT, *END], request=request)
    beta = sent["headers"].get("anthropic-beta", "")
    assert ("thinking-binding-controls-2026-08-01" in beta) is checked
    binding = {"prefix_mismatch_behavior": "drop_block"}
    thinking = {"type": "adaptive", "block_binding": binding}
    assert sent["body"].get("thinking") == (thinking if checked else None)


def test_the_binding_rule_keeps_the_chosen_effort_and_a_switched_off_thinking():
    request = ModelRequest(
        "claude-sonnet-5-6", "", [Message("user", "hi")], reasoning_effort="high"
    )
    body = AnthropicProvider("https://example.test").build_body(request)
    assert body["output_config"] == {"effort": "high"}
    assert body["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
    off = ModelRequest("claude-haiku-5-5", "", [Message("user", "hi")], reasoning_effort="none")
    body = AnthropicProvider("https://example.test").build_body(off)
    assert body["thinking"] == {"type": "disabled"}  # the field is a 400 beside "disabled"


def test_a_server_that_does_not_know_the_binding_rule_is_asked_without_it():
    seen = []

    def handler(req):
        seen.append((json.loads(req.content), req.headers.get("anthropic-beta")))
        if req.headers.get("anthropic-beta"):
            text = "thinking.adaptive.block_binding: Extra inputs are not permitted"
            return httpx.Response(400, text=text)
        data = "".join("data: " + json.dumps(e) + "\n\n" for e in [*TEXT, *END])
        return httpx.Response(200, text=data, headers={"content-type": "text/event-stream"})

    async def invoke():
        provider = AnthropicProvider("https://example.test", "key")
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        request = ModelRequest("claude-sonnet-5-6", "", [Message("user", "hi")])
        try:
            await provider.complete(request)
            await provider.complete(request)
        finally:
            await provider.aclose()

    asyncio.run(invoke())
    assert [beta is not None for _body, beta in seen] == [True, False, False]
    assert "thinking" not in seen[-1][0]


def test_newer_claude_models_have_a_stand_in():
    stand_in = AnthropicProvider.stand_in
    assert stand_in("claude-sonnet-5-6") == "claude-sonnet-5-5"
    assert stand_in("claude-opus-5-6") == "claude-opus-4-8"
    assert stand_in("claude-haiku-5-5") is None
    assert stand_in("some-other-model") is None


def test_a_chat_keeps_its_cache_for_an_hour():
    """A person often answers after more than five minutes; then the whole conversation was
    written to the cache again, at 25 times the price of reading it."""

    def marks(**extra):
        request = ModelRequest(
            "claude-sonnet-5-6",
            "system",
            [Message("user", "a"), Message("assistant", "b"), Message("user", "c")],
            **extra,
        )
        body = AnthropicProvider("https://example.test", "key").build_body(request)
        blocks = [*body["system"], *(b for m in body["messages"] for b in m["content"])]
        return [b["cache_control"] for b in blocks if "cache_control" in b]

    assert marks() == [{"type": "ephemeral"}] * 3
    assert marks(pauses=True) == [{"type": "ephemeral", "ttl": "1h"}] * 3


def test_an_hour_in_the_cache_costs_double():
    start = {
        "input_tokens": 10,
        "cache_creation_input_tokens": 400,
        "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 300},
    }
    result, _ = run([{"type": "message_start", "message": {"usage": start}}, *TEXT, *END])
    usage = result.usage
    assert (usage.written_tokens, usage.kept_tokens) == (400, 300)
    usage.output_tokens = 0
    dollars = (10 * 2 + 100 * 2.5 + 300 * 4) / 1e6
    assert Price(2, 10, 0.1).cost(usage) == pytest.approx(dollars)


@pytest.mark.parametrize("status", [200, 400])
def test_the_cache_is_read_once_more_without_output(status):
    sent = []

    def handler(req):
        sent.append((json.loads(req.content), req.headers.get("anthropic-beta")))
        usage = {"input_tokens": 3, "cache_read_input_tokens": 900, "output_tokens": 0}
        return httpx.Response(status, json={"content": [], "usage": usage})

    async def invoke(request):
        provider = AnthropicProvider("https://example.test", "key")
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        body = provider.build_body(request)
        try:
            return body, await provider.keep_warm(request)
        finally:
            await provider.aclose()

    request = ModelRequest("claude-sonnet-5-6", "system", [Message("user", "hello")])
    body, usage = asyncio.run(invoke(request))
    assert len(sent) == 1
    assert sent[0][0] == {**{k: v for k, v in body.items() if k != "stream"}, "max_tokens": 0}
    assert "thinking-binding" in sent[0][1]
    assert usage == (
        Usage(input_tokens=903, cached_tokens=900, requests=1) if status == 200 else None
    )
    request.pauses = True  # a chat: its entry lives an hour
    assert asyncio.run(invoke(request))[1] is None
    assert len(sent) == 1


def test_what_json_cannot_carry_is_replaced_not_a_dead_chat():
    messages = [
        Message("user", "half \ud83d and whole \ud83d\ude00"),
        Message(
            "assistant", "\n\n", tool_calls=[ToolCall("t1", "sum", '{"x": NaN, "s": "\\ud83d"}')]
        ),
        Message("tool", "ok", tool_call_id="t1", name="sum"),
    ]
    _, sent = run([*TEXT, *END], request=ModelRequest("model", "system", messages))
    first, second, _ = sent["body"]["messages"]
    assert first["content"][0]["text"] == "half \ufffd and whole \U0001f600"
    (use,) = second["content"]  # no text block of spaces
    assert use["input"] == {"x": "nan", "s": "\ufffd"}
    assert sent["headers"]["content-type"] == "application/json"
