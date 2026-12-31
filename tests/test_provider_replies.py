"""What every provider protocol must do alike: replies, tool calls, usage, errors."""

import json

import pytest
from tests.provider_kit import ANTHROPIC, GEMINI, RESPONSES

from karox6.core.messages import Message, ToolCall
from karox6.providers.base import ModelRequest, ProviderError, ToolSpec

pytestmark = pytest.mark.parametrize(
    "wire", [ANTHROPIC, GEMINI, RESPONSES], ids=["anthropic", "gemini", "responses"]
)


@pytest.mark.parametrize(
    ("status", "code"),
    [(429, "rate_limit"), (500, "server"), (400, "context_window"), (401, "auth")],
)
def test_errors(wire, status, code):
    with pytest.raises(ProviderError) as exc:
        wire.run([], status, {"retry-after": "3"})
    assert exc.value.code == code
    if status == 429:
        assert exc.value.retry_after == 3


def test_empty(wire):
    with pytest.raises(ProviderError) as exc:
        wire.run(wire.end)
    assert exc.value.code == "empty_response"


def test_truncated(wire):
    with pytest.raises(ProviderError) as exc:
        wire.run([])
    assert exc.value.code == "transport"


def test_text(wire):
    result, captured = wire.run(wire.text + wire.end)
    assert result.message.content == "hello"
    assert result.finish_reason == "stop"
    assert captured["body"]


def test_length(wire):
    result, _ = wire.run(wire.length)
    assert result.finish_reason == "length"


def test_tools(wire):
    result, _ = wire.run(wire.tool + wire.tool_end)
    assert result.message.tool_calls[0].name == "lookup"
    assert json.loads(result.message.tool_calls[0].arguments) == {"x": 1}
    assert result.finish_reason == "tool_calls"


def test_reasoning(wire):
    result, _ = wire.run(wire.reasoning + wire.text + wire.end)
    assert result.message.reasoning == "think"


def test_usage(wire):
    result, _ = wire.run(wire.text + wire.usage_end)
    assert result.usage.input_tokens == 10
    assert result.usage.cached_tokens == 2
    assert result.usage.output_tokens == 5


def test_body(wire):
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
    _, captured = wire.run(wire.text + wire.end, request=request)
    body = captured["body"]
    assert "tools" in body
    assert "system" in json.dumps(body)
    assert "lookup" in json.dumps(body)
    assert "ok" in json.dumps(body)
