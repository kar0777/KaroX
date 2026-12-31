"""A stream that goes silent, and lines of an event stream."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from tests.retry_kit import request

from karox6.providers.base import ProviderError


def _sse(*chunks):
    import json

    return "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)


def _chunk(delta, finish=None, usage=None):
    out = {"choices": [{"delta": delta, "finish_reason": finish}]}
    if usage:
        out["usage"] = usage
    return out


def _streaming_provider(parts, idle_s=0.05):
    """An OpenAI-compatible provider whose reply arrives as ``parts``: strings are sent,
    numbers are pauses in seconds. Returns (provider, number of requests seen)."""
    import httpx

    from karox6.providers.openai_chat import OpenAIChatProvider

    class Paced(httpx.AsyncByteStream):
        async def __aiter__(self):
            for part in parts:
                if isinstance(part, str):
                    yield part.encode()
                else:
                    await asyncio.sleep(part)

    seen = []

    def handler(http_request):
        seen.append(1)
        return httpx.Response(200, stream=Paced())

    provider = OpenAIChatProvider("https://example.test", stream=True, stream_idle_s=idle_s)
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return provider, seen


def _complete(provider):
    async def go():
        try:
            return await asyncio.wait_for(provider.complete(request(), None), 5)
        finally:
            await provider.aclose()

    return asyncio.run(go())


def test_a_stream_that_stalls_mid_answer_is_a_timeout_not_a_long_hang():
    provider, _ = _streaming_provider([_sse(_chunk({"content": "half an ans"})), 30.0])
    started = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        _complete(provider)
    assert caught.value.code == "timeout"  # so the retry policy asks again
    assert "stalled" in str(caught.value)
    assert time.monotonic() - started < 3


def test_silence_while_the_model_is_still_thinking_is_not_a_stall():
    usage = {"prompt_tokens": 5, "completion_tokens": 3}
    provider, _ = _streaming_provider(
        [
            _sse(_chunk({"reasoning_content": "let me think"})),
            0.3,  # six times the idle limit, but no answer token has arrived yet
            _sse(_chunk({"content": "done"}, "stop", usage)) + "data: [DONE]\n\n",
        ]
    )
    reply = _complete(provider)
    assert reply.message.content == "done"
    assert reply.message.reasoning == "let me think"


def test_a_stall_after_the_reply_finished_keeps_the_reply():
    usage = {"prompt_tokens": 5, "completion_tokens": 3}
    provider, seen = _streaming_provider([_sse(_chunk({"content": "done"}, "stop", usage)), 30.0])
    reply = _complete(provider)  # only [DONE] is missing: not worth paying for again
    assert reply.message.content == "done"
    assert len(seen) == 1


def test_keep_alive_pings_do_not_hide_a_stalled_answer():
    pings = []
    for _ in range(40):  # 40 x 20 ms of pings: far past the 50 ms idle limit
        pings += [': ping\n\nevent: ping\ndata: {"type": "ping"}\n\n', 0.02]
    provider, _ = _streaming_provider([_sse(_chunk({"content": "half an ans"})), *pings, 30.0])
    started = time.monotonic()
    with pytest.raises(ProviderError) as caught:
        _complete(provider)
    assert caught.value.code == "timeout"
    assert time.monotonic() - started < 0.6


def test_a_steady_answer_longer_than_the_idle_limit_is_not_a_stall():
    usage = {"prompt_tokens": 5, "completion_tokens": 40}
    parts = []
    for _ in range(30):  # 30 x 20 ms of real tokens: past the 200 ms idle limit in total
        parts += [_sse(_chunk({"content": "x"})), 0.02]
    parts.append(_sse(_chunk({}, "stop", usage)) + "data: [DONE]\n\n")
    provider, _ = _streaming_provider(parts, idle_s=0.2)
    assert _complete(provider).message.content == "x" * 30


def test_an_empty_content_filter_stop_is_reported_not_retried():
    usage = {"prompt_tokens": 5, "completion_tokens": 0}
    provider, seen = _streaming_provider(
        [_sse(_chunk({}, "content_filter", usage)) + "data: [DONE]\n\n"]
    )
    assert _complete(provider).finish_reason == "content_filter"
    assert len(seen) == 1


def test_a_line_separator_inside_a_json_string_does_not_split_the_event():
    # Servers may leave U+2028 / U+2029 / U+0085 unescaped in JSON (ensure_ascii=False);
    # httpx's aiter_lines split there and every retry failed with "invalid JSON".
    text = "a\N{LINE SEPARATOR}b\N{PARAGRAPH SEPARATOR}c\N{NEXT LINE}d"
    usage = {"prompt_tokens": 5, "completion_tokens": 3}
    body = (
        "data: "
        + json.dumps(_chunk({"content": text}), ensure_ascii=False)
        + "\r\n\r\n"
        + _sse(_chunk({}, "stop", usage))
        + "data: [DONE]\n\n"
    )
    provider, _ = _streaming_provider([body])
    assert _complete(provider).message.content == text


def test_sse_lines_end_only_at_cr_lf_or_crlf():
    from karox6.providers.base import sse_lines

    async def collect(chunks):
        async def gen():
            for chunk in chunks:
                yield chunk

        return [line async for line in sse_lines(gen())]

    chunks = ["a\N{LINE SEPARATOR}b\x0bc\n", "\n", "d\r", "\ne\rf", "\n", "tail"]
    assert asyncio.run(collect(chunks)) == ["a\N{LINE SEPARATOR}b\x0bc", "", "d", "e", "f", "tail"]
