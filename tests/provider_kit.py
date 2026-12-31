"""One request to a provider, and the events with which each protocol says the same thing."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

import httpx

from karox6.core.messages import Message
from karox6.providers.anthropic import AnthropicProvider
from karox6.providers.base import ModelRequest
from karox6.providers.gemini import GeminiProvider
from karox6.providers.openai_responses import OpenAIResponsesProvider


@dataclass(frozen=True)
class Wire:
    """A protocol: its provider and the events of a few ordinary replies."""

    provider: Any
    end: list[dict]
    text: list[dict]
    length: list[dict]
    tool: list[dict]
    tool_end: list[dict]
    reasoning: list[dict]
    usage_end: list[dict]

    def run(self, events, status=200, headers=None, request=None, body=None):
        """Answer one request with `events`; returns the response and what was sent."""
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
            provider = self.provider("https://example.test", "key")
            provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            try:
                return await provider.complete(
                    request or ModelRequest("model", "system", [Message("user", "hello")])
                )
            finally:
                await provider.aclose()

        return asyncio.run(invoke()), captured


ANTHROPIC = Wire(
    AnthropicProvider,
    end=[{"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, {"type": "message_stop"}],
    text=[
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "hello"},
        },
    ],
    length=[
        {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}},
        {"type": "message_stop"},
    ],
    tool=[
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
    ],
    tool_end=[
        {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
        {"type": "message_stop"},
    ],
    reasoning=[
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
    ],
    usage_end=[
        {
            "type": "message_start",
            "message": {"usage": {"input_tokens": 8, "cache_read_input_tokens": 2}},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 5},
        },
        {"type": "message_stop"},
    ],
)

GEMINI = Wire(
    GeminiProvider,
    end=[{"candidates": [{"finishReason": "STOP"}]}],
    text=[{"candidates": [{"content": {"parts": [{"text": "hello"}]}}]}],
    length=[{"candidates": [{"finishReason": "MAX_TOKENS"}]}],
    tool=[
        {
            "candidates": [
                {"content": {"parts": [{"functionCall": {"name": "lookup", "args": {"x": 1}}}]}}
            ]
        }
    ],
    tool_end=[{"candidates": [{"finishReason": "STOP"}]}],
    reasoning=[{"candidates": [{"content": {"parts": [{"text": "think", "thought": True}]}}]}],
    usage_end=[
        {
            "usageMetadata": {
                "promptTokenCount": 10,
                "cachedContentTokenCount": 2,
                "candidatesTokenCount": 4,
                "thoughtsTokenCount": 1,
            },
            "candidates": [{"finishReason": "STOP"}],
        }
    ],
)

RESPONSES = Wire(
    OpenAIResponsesProvider,
    end=[{"type": "response.completed", "response": {}}],
    text=[{"type": "response.output_text.delta", "delta": "hello"}],
    length=[
        {
            "type": "response.incomplete",
            "response": {"incomplete_details": {"reason": "max_output_tokens"}},
        }
    ],
    tool=[
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {"type": "function_call", "call_id": "id", "name": "lookup"},
        },
        {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '{"x":'},
        {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": "1}"},
    ],
    tool_end=[{"type": "response.completed", "response": {}}],
    reasoning=[{"type": "response.reasoning_summary_text.delta", "delta": "think"}],
    usage_end=[
        {
            "type": "response.completed",
            "response": {
                "usage": {
                    "input_tokens": 10,
                    "input_tokens_details": {"cached_tokens": 2},
                    "output_tokens": 5,
                }
            },
        }
    ],
)
