"""The Messages protocol: replies, refusals, errors, the prompt cache."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from tests.provider_kit import ANTHROPIC as WIRE

from karox6.core.messages import Message, Price, ToolCall, Usage
from karox6.providers.anthropic import AnthropicProvider
from karox6.providers.base import ModelRequest, ProviderError

run = WIRE.run


def test_writing_to_the_cache_costs_a_quarter_more():
    start = {"input_tokens": 10, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 400}
    result, _ = run([{"type": "message_start", "message": {"usage": start}}, *WIRE.text, *WIRE.end])
    usage = result.usage
    assert (usage.input_tokens, usage.cached_tokens, usage.written_tokens) == (610, 200, 400)
    usage.output_tokens = 1000
    # 10 fresh and 400 written at 1.25 of the input price, 200 read, 1,000 out
    dollars = (10 * 0.10 + 400 * 0.125 + 200 * 0.01 + 1000 * 0.50) / 1e6
    assert Price(0.10, 0.50, 0.01).cost(usage) == pytest.approx(dollars)
    total = Usage()
    total.add(usage)
    assert Usage.from_dict(total.to_dict()) == total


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
        run([*WIRE.text, {"type": "error", "error": error}])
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
    result, _ = run([*WIRE.text, stop, {"type": "message_stop"}])
    assert result.finish_reason == "content_filter"


def test_a_reply_stopped_by_the_context_window_asks_for_a_smaller_conversation():
    stop = {"type": "message_delta", "delta": {"stop_reason": "model_context_window_exceeded"}}
    with pytest.raises(ProviderError) as exc:
        run([*WIRE.text, stop, {"type": "message_stop"}])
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
    _, captured = run([*WIRE.text, *WIRE.end], request=request)
    roles = [m["role"] for m in captured["body"]["messages"]]
    assert roles == ["user"]  # both user turns merged; no empty assistant message
    assert all(m["content"] for m in captured["body"]["messages"])


def test_reading_stops_at_done_even_if_the_connection_stays_open():
    class OpenAfterDone(httpx.AsyncByteStream):
        async def __aiter__(self):
            body = "".join("data: " + json.dumps(e) + "\n\n" for e in [*WIRE.text, *WIRE.end])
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
    result, _ = run([{"type": "message_start", "message": {"usage": start}}, *WIRE.text, *WIRE.end])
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
    _, sent = run([*WIRE.text, *WIRE.end], request=ModelRequest("model", "system", messages))
    first, second, _ = sent["body"]["messages"]
    assert first["content"][0]["text"] == "half \ufffd and whole \U0001f600"
    (use,) = second["content"]  # no text block of spaces
    assert use["input"] == {"x": "nan", "s": "\ufffd"}
    assert sent["headers"]["content-type"] == "application/json"
