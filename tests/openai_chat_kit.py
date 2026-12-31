"""Requests and streamed replies of the chat protocol."""

from __future__ import annotations

import asyncio
import json

import httpx

from karox6.core.messages import Message
from karox6.providers.base import ModelRequest
from karox6.providers.openai_chat import OpenAIChatProvider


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


def stream_then_reset(body: str):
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


def call(name=None, arguments=None, **more):
    return chunk({"tool_calls": [{"function": {"name": name, "arguments": arguments}, **more}]})
