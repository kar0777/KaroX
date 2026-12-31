"""Errors, retries and broken streams of the chat protocol."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from tests.openai_chat_kit import chunk, request, run_response, sse, stream_then_reset

from karox6.core.messages import Message
from karox6.providers.base import ModelRequest, ProviderError
from karox6.providers.openai_chat import OpenAIChatProvider
from karox6.providers.retry import RETRYABLE, RetryPolicy, complete_with_retry


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (429, "busy", "rate_limit"),
        (500, "oops", "server"),
        (400, "maximum context length exceeded", "context_window"),
        (401, "no", "auth"),
    ],
)
def test_http_errors(status, body, code):
    with pytest.raises(ProviderError) as exc:
        run_response(body, status=status, headers={"retry-after": "2"})
    assert exc.value.code == code
    if status == 429:
        assert exc.value.retry_after == 2.0


@pytest.mark.parametrize(
    "refusal",
    [
        "This model's maximum prompt length is 131072 but the request contains 144548 tokens.",
        "the request exceeds the available context size, try increasing it",
        "request (4390 tokens) exceeds the available context size (4096 tokens), try increasing it",
        "Input is too long for requested model.",
        "prompt is too long: 213000 tokens > 200000 maximum",
        "input length and `max_tokens` exceed context limit: 196280 + 21333 > 200000",
        "The input token count (1200000) exceeds the maximum number of tokens allowed (1048576).",
        "Prompt exceeds max length",
        "Invalid request: Your request exceeded model token limit: 262144",
        "<400> InternalError.Algo.InvalidParameter: Range of input length should be [1, 129024]",
        "Please reduce the length of the messages or completion.",
        "prompt token count of 131072 exceeds the limit of 128000",
        "litellm.BadRequestError: " + "wrapped " * 100 + "prompt is too long: 9 tokens > 8 maximum",
    ],
)
def test_a_context_overflow_in_other_servers_words(refusal):
    # xAI, llama.cpp, Bedrock, Anthropic (twice) and Gemini behind an OpenAI-compatible route:
    # each must lead to a smaller conversation, not to the end of the run.
    with pytest.raises(ProviderError) as exc:
        run_response(json.dumps({"error": {"message": refusal}}), status=400)
    assert exc.value.code == "context_window"


def test_a_gateway_500_wrapping_anthropics_overflow_is_not_retried_as_a_fault():
    body = '{"error": {"message": "upstream: prompt is too long: 213000 tokens > 200000 maximum"}}'
    with pytest.raises(ProviderError) as exc:
        run_response(body, status=502)
    assert exc.value.code == "context_window"


def test_incomplete_stream():
    with pytest.raises(ProviderError) as exc:
        run_response("data: " + json.dumps(chunk({"content": "partial"})) + "\n\n")
    assert exc.value.code == "transport"


def test_stream_error():
    with pytest.raises(ProviderError) as exc:
        run_response(sse({"error": {"code": 429, "message": "busy"}}))
    assert exc.value.code == "rate_limit"


@pytest.mark.parametrize(("status", "succeeds", "count"), [(429, True, 2), (401, False, 1)])
def test_retry(status, succeeds, count):
    async def go():
        calls = []

        def handler(req):
            calls.append(req)
            if len(calls) == 1:
                return httpx.Response(status, text="failure")
            return httpx.Response(200, text=sse(chunk({"content": "ok"}, "stop")))

        provider = OpenAIChatProvider("https://example.test")
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            if succeeds:
                assert (
                    await complete_with_retry(
                        provider, request(), policy=RetryPolicy(initial_delay_s=0.001)
                    )
                ).message.content == "ok"
            else:
                with pytest.raises(ProviderError):
                    await complete_with_retry(
                        provider, request(), policy=RetryPolicy(initial_delay_s=0.001)
                    )
            assert len(calls) == count
        finally:
            await provider.aclose()

    asyncio.run(go())


def test_rate_limit_retries_until_budget():
    from karox6.core.messages import Message, Usage
    from karox6.providers.base import ModelResponse

    class Flaky:
        name = "flaky"

        def __init__(self, failures, code="rate_limit", status=None):
            self.failures, self.code, self.status, self.calls = failures, code, status, 0

        async def complete(self, request, on_delta=None):
            self.calls += 1
            if self.calls <= self.failures:
                raise ProviderError(self.code, "busy", status=self.status)
            return ModelResponse(Message("assistant", "ok"), Usage(), "stop", None)

        async def aclose(self):
            pass

    async def go():
        fast = RetryPolicy(initial_delay_s=0.001, rate_limit_max_delay_s=0.002)
        # Far more than max_retries rate limits are waited out within the budget.
        provider = Flaky(12)
        assert (await complete_with_retry(provider, request(), policy=fast)).message.content == "ok"
        assert provider.calls == 13
        # Other retryable errors still stop after max_retries.
        provider = Flaky(12, code="server")
        with pytest.raises(ProviderError):
            await complete_with_retry(provider, request(), policy=fast)
        assert provider.calls == fast.max_retries + 1
        # The waiting budget bounds rate limits.
        tight = RetryPolicy(
            initial_delay_s=0.01, rate_limit_max_delay_s=0.01, jitter=0.0, rate_limit_budget_s=0.035
        )
        provider = Flaky(100)
        with pytest.raises(ProviderError):
            await complete_with_retry(provider, request(), policy=tight)
        assert provider.calls == 4
        # "Service unavailable" outages are waited out like rate limits...
        for status in (502, 503, 529):
            provider = Flaky(12, code="server", status=status)
            reply = await complete_with_retry(provider, request(), policy=fast)
            assert reply.message.content == "ok"
            assert provider.calls == 13
        # ...on their own budget, while a plain 500 keeps the short policy.
        provider = Flaky(100, code="server", status=503)
        short = RetryPolicy(
            initial_delay_s=0.01,
            rate_limit_max_delay_s=0.01,
            jitter=0.0,
            unavailable_budget_s=0.035,
        )
        with pytest.raises(ProviderError):
            await complete_with_retry(provider, request(), policy=short)
        assert provider.calls == 4
        provider = Flaky(12, code="server", status=500)
        with pytest.raises(ProviderError):
            await complete_with_retry(provider, request(), policy=fast)
        assert provider.calls == fast.max_retries + 1

        # A long 503 spell does not use up the quick retries of a later plain 500.
        class Mixed(Flaky):
            async def complete(self, request, on_delta=None):
                self.calls += 1
                if self.calls <= 8:
                    raise ProviderError("server", "unavailable", status=503)
                if self.calls == 9:
                    raise ProviderError("server", "oops", status=500)
                return ModelResponse(Message("assistant", "ok"), Usage(), "stop", None)

        provider = Mixed(0)
        assert (await complete_with_retry(provider, request(), policy=fast)).message.content == "ok"
        assert provider.calls == 10

    asyncio.run(go())


def test_gateway_fault_mentioning_the_context_window_is_retried():
    with pytest.raises(ProviderError) as exc:
        run_response("failed to load context window configuration", status=503)
    assert exc.value.code == "server"


def test_reset_mid_reply_is_a_transport_error():
    with pytest.raises(ProviderError) as exc:
        stream_then_reset("data: " + json.dumps(chunk({"content": "par"})) + "\n\n")
    assert exc.value.code == "transport"


def test_gateway_500_wrapping_a_context_overflow():
    with pytest.raises(ProviderError) as exc:
        run_response('{"error": "maximum context length is 128000 tokens"}', status=500)
    assert exc.value.code == "context_window"


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (429, '{"error": {"code": "insufficient_quota", "message": "available tokens exhausted"}}'),
        (402, '{"error": {"message": "Insufficient Balance"}}'),
        (429, '{"error": {"code": "daily_usage_exceeded"}}'),
    ],
)
def test_used_up_quota_is_not_waited_out(status, body):
    with pytest.raises(ProviderError) as exc:
        run_response(body, status=status)
    assert exc.value.code == "quota"
    assert exc.value.code not in RETRYABLE


def test_a_reply_the_server_broke_off_is_asked_for_again():
    call = {"index": 0, "id": "c", "function": {"name": "write", "arguments": "{}"}}
    with pytest.raises(ProviderError) as caught:
        run_response(sse(chunk({"tool_calls": [call]}, "abort")))
    assert caught.value.code in RETRYABLE


def test_an_empty_reply_tells_what_it_cost():
    usage = {"prompt_tokens": 5, "completion_tokens": 7}
    body = sse(chunk({"reasoning_content": "hm"}, "stop"), {"choices": [], "usage": usage})
    with pytest.raises(ProviderError) as caught:
        run_response(body)
    assert caught.value.usage.output_tokens == 7


def test_a_refused_reasoning_text_is_not_sent_again():
    def handler(http_request):
        body = json.loads(http_request.content)
        if any("reasoning_text" in m for m in body["messages"]):
            return httpx.Response(400, text="Unknown parameter: messages[1].reasoning_text")
        return httpx.Response(200, text=sse(chunk({"content": "ok"}, "stop")))

    async def go():
        provider = OpenAIChatProvider("https://example.test")
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        thought = Message(
            "assistant", "a", reasoning="t", extra={"reasoning_field": "reasoning_text"}
        )
        history = [Message("user", "1"), thought, Message("user", "2")]
        try:
            return await provider.complete(ModelRequest("m", "s", history))
        finally:
            await provider.aclose()

    assert asyncio.run(go()).message.content == "ok"
