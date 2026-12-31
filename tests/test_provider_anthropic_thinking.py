"""The Messages protocol: thinking, effort, and what is sent back of it."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from tests.provider_kit import ANTHROPIC as WIRE

from karox6.core.messages import Message
from karox6.providers.anthropic import AnthropicProvider
from karox6.providers.base import ModelRequest

run = WIRE.run


def test_thinking_roundtrip_and_merge():
    events = [
        *WIRE.reasoning,
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "signature_delta", "signature": "sig"},
        },
        *WIRE.text,
        *WIRE.end,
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
    _, captured = run(WIRE.text + WIRE.end, request=request)
    messages = captured["body"]["messages"]
    assert len(messages) == 3
    assert len(messages[0]["content"]) == 2
    assert messages[1]["content"][0]["signature"] == "sig"
    assert messages[2]["content"][0]["type"] == "tool_result"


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
    _, sent = run([*WIRE.text, *WIRE.end], request=request)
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
        data = "".join("data: " + json.dumps(e) + "\n\n" for e in [*WIRE.text, *WIRE.end])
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
