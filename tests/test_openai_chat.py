import asyncio
import json

import httpx
import pytest

from karox6.core.messages import Message, ToolCall
from karox6.providers.base import ModelRequest, ProviderError, ToolSpec
from karox6.providers.openai_chat import OpenAIChatProvider
from karox6.providers.retry import RETRYABLE, RetryPolicy, complete_with_retry


def request():
    return ModelRequest("model", "system", [Message("user", "hello")])


def sse(*chunks):
    return "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"


def chunk(delta, finish=None):
    return {"choices": [{"delta": delta, "finish_reason": finish}]}


def run_response(body, *, status=200, headers=None, stream=True, req=None, callback=None):
    async def go():
        captured = []

        def handler(http_request):
            captured.append(json.loads(http_request.content))
            return httpx.Response(status, text=body, headers=headers)

        provider = OpenAIChatProvider("https://example.test", stream=stream)
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            result = await provider.complete(req or request(), callback)
            return result, captured[0]
        finally:
            await provider.aclose()

    return asyncio.run(go())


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


def _stream_then_reset(body: str):
    class Reset(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield body.encode()
            raise httpx.ReadError("connection reset")

    async def go():
        calls = []

        def handler(http_request):
            calls.append(1)
            return httpx.Response(200, stream=Reset())

        provider = OpenAIChatProvider("https://example.test", stream=True)
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            return await provider.complete(request(), None), len(calls)
        finally:
            await provider.aclose()

    return asyncio.run(go())


def test_reset_after_the_reply_finished_keeps_it():
    result, calls = _stream_then_reset(sse(chunk({"content": "ok"}, "stop")))
    assert result.message.content == "ok"
    assert calls == 1
    usage = {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1}}
    no_done = "".join(
        "data: " + json.dumps(c) + "\n\n" for c in (chunk({"content": "ok"}, "stop"), usage)
    )
    result, _ = _stream_then_reset(no_done)
    assert result.message.content == "ok"
    # Without usage the max_tokens check cannot run: retried, not kept.
    with pytest.raises(ProviderError):
        _stream_then_reset("data: " + json.dumps(chunk({"content": "ok"}, "stop")) + "\n\n")


def test_what_the_server_says_about_the_end_is_kept_for_diagnosis():
    """ReformBoss ended a reply mid-word with finish_reason "stop": only its own fields
    on the last chunk could tell such a reply apart, and they were dropped."""
    last = chunk({"content": ""}, "stop")
    last["choices"][0]["response_error"] = {
        "format_error": None,
        "content_validation": ["valid_text_chunk"],
    }
    last["choices"][0]["matched_stop"] = 1
    result, _ = run_response(sse(chunk({"content": "Продукт рабо"}), last))
    assert result.finish_reason == "stop"
    # the stop token id comes with every normal end: not kept
    assert result.provider_notes == {
        "response_error": {"format_error": None, "content_validation": ["valid_text_chunk"]}
    }
    assert result.flagged == ""  # a good reply by the server's own check
    plain, _ = run_response(sse(chunk({"content": "hi"}, "stop")))
    assert plain.provider_notes == {}  # nothing extra: nothing kept


def test_a_reply_the_server_flags_as_broken_is_marked():
    last = chunk({"content": ""}, "stop")
    last["choices"][0]["response_error"] = {
        "format_error": "unterminated_text",
        "details": ["y" * 1000],  # a long detail must not hide the flag
    }
    last["choices"][0]["native_finish_reason"] = "x" * 2000
    last["choices"][0]["matched_stop"] = True  # not a token id: kept
    result, _ = run_response(sse(chunk({"content": "Продукт рабо"}), last))
    assert result.flagged == "unterminated_text"
    assert result.provider_notes["response_error"]["details"]["chars"] > 1000
    huge = result.provider_notes["native_finish_reason"]
    assert huge["chars"] == 2002  # marked, never a cut-off dict
    assert len(huge["clipped"]) == 600
    assert result.provider_notes["matched_stop"] is True


@pytest.mark.parametrize("odd", ["truncated", ["x"], {"format_error": 1}, {"format_error": {}}])
def test_an_odd_response_error_does_not_break_the_reply(odd):
    last = chunk({"content": ""}, "stop")
    last["choices"][0]["response_error"] = odd
    result, _ = run_response(sse(chunk({"content": "ok"}), last))
    assert result.message.content == "ok"
    assert result.flagged == ("1" if odd == {"format_error": 1} else "")


def test_the_raw_finish_reason_is_kept_when_it_was_renamed():
    result, _ = run_response(sse(chunk({"content": "done"}, "end_turn")))
    assert result.finish_reason == "stop"
    assert result.provider_notes == {"finish_reason": "end_turn"}


def test_a_reply_aborted_by_the_server_reports_what_it_added():
    last = chunk({"content": ""}, "abort")
    last["choices"][0]["response_error"] = {"format_error": "aborted", "log": "z" * 900}
    last["choices"][0]["native_finish_reason"] = "upstream_timeout"
    with pytest.raises(ProviderError) as exc:
        run_response(sse(chunk({"content": "half"}), last))
    assert "aborted" in str(exc.value)
    assert "upstream_timeout" in str(exc.value)  # a long field does not hide the next


def test_done_with_usage_but_no_finish_reason_is_kept():
    usage = {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1}}
    result, _ = run_response(sse(chunk({"content": "whole answer"}), usage))
    assert result.message.content == "whole answer"


def test_gateway_fault_mentioning_the_context_window_is_retried():
    with pytest.raises(ProviderError) as exc:
        run_response("failed to load context window configuration", status=503)
    assert exc.value.code == "server"


def test_reset_mid_reply_is_a_transport_error():
    with pytest.raises(ProviderError) as exc:
        _stream_then_reset("data: " + json.dumps(chunk({"content": "par"})) + "\n\n")
    assert exc.value.code == "transport"


def test_done_without_a_finish_reason_is_not_an_answer():
    with pytest.raises(ProviderError) as exc:
        run_response(sse(chunk({"content": "I will now edit"})))
    assert exc.value.code == "transport"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        ({"code": "rate_limit_exceeded", "message": "slow down"}, "rate_limit"),
        ({"code": "context_length_exceeded", "message": "too long"}, "context_window"),
        ({"type": "server_error", "message": "boom"}, "server"),
    ],
)
def test_stream_error_with_a_string_code(error, code):
    with pytest.raises(ProviderError) as exc:
        run_response(sse({"error": error}))
    assert exc.value.code == code


def test_a_bare_string_error_in_the_stream_that_names_an_overflow():
    # Some routes send {"error": "<text>"} with no code or type (xAI through gRPC bridges).
    refusal = "This model's maximum prompt length is 256000 but the request contains 300000 tokens."
    with pytest.raises(ProviderError) as exc:
        run_response(sse({"error": refusal}))
    assert exc.value.code == "context_window"
    with pytest.raises(ProviderError) as exc:
        run_response(sse({"error": "upstream connect error or disconnect/reset before headers"}))
    assert exc.value.code == "server"


def test_gateway_500_wrapping_a_context_overflow():
    with pytest.raises(ProviderError) as exc:
        run_response('{"error": "maximum context length is 128000 tokens"}', status=500)
    assert exc.value.code == "context_window"


def test_reasoning_only_reply_has_string_content_on_the_wire():
    from karox6.providers.openai_chat import to_wire

    assert to_wire(Message("assistant", ""))["content"] == ""


def test_reset_after_complete_tool_calls_keeps_them_without_usage():
    call = {"index": 0, "id": "c1", "function": {"name": "read", "arguments": '{"path": "a"}'}}
    result, calls = _stream_then_reset(
        "data: " + json.dumps(chunk({"tool_calls": [call]}, "tool_calls")) + "\n\n"
    )
    assert calls == 1  # not paid for twice
    assert json.loads(result.message.tool_calls[0].arguments) == {"path": "a"}
    cut = {"index": 0, "id": "c1", "function": {"name": "read", "arguments": '{"path": "a'}}
    with pytest.raises(ProviderError):  # incomplete arguments: not a finished reply
        _stream_then_reset(
            "data: " + json.dumps(chunk({"tool_calls": [cut]}, "tool_calls")) + "\n\n"
        )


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


def test_a_reply_the_server_aborted_is_not_a_final_answer():
    with pytest.raises(ProviderError) as exc:
        run_response(sse(chunk({"content": "Now I will fix the"}, "abort")))
    assert exc.value.code == "server"  # retried like any server error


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


def call(name=None, arguments=None, **more):
    return chunk({"tool_calls": [{"function": {"name": name, "arguments": arguments}, **more}]})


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


@pytest.mark.parametrize("stream", [True, False])
def test_a_refusal_that_quotes_a_call_runs_nothing(stream):
    tool = ToolSpec("bash", "", {"type": "object", "properties": {}})
    said = 'I will not run <tool_call>{"name": "bash", "arguments": {}}</tool_call>'
    message = {"content": None, "refusal": said}
    body = {"choices": [{"message": message, "finish_reason": "stop"}]}
    given = sse(chunk(message, "stop")) if stream else json.dumps(body)
    request = ModelRequest(model="m", system="", messages=[], tools=[tool])
    response = run_response(given, stream=stream, req=request)[0]
    assert response.message.tool_calls == []
    assert response.message.content == said


def test_a_second_version_of_the_reply_is_left_out():
    def said(index, name):
        call = {"index": 0, "id": name, "function": {"name": name, "arguments": "{}"}}
        return {"choices": [{"index": index, "delta": {"content": name, "tool_calls": [call]}}]}

    body = sse(said(0, "one"), said(1, "two"), chunk({}, "tool_calls"))
    message = run_response(body)[0].message
    assert (message.content, [c.name for c in message.tool_calls]) == ("one", ["one"])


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


def test_a_filtered_reply_as_long_as_the_limit_is_still_filtered():
    req = request()
    req.max_output_tokens = 7
    usage = {"prompt_tokens": 5, "completion_tokens": 7}
    body = sse(chunk({"content": "x"}, "content_filter"), {"choices": [], "usage": usage})
    assert run_response(body, req=req)[0].finish_reason == "content_filter"
