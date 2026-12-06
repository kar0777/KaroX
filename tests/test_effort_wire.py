"""Wire-format regressions for reasoning effort across providers and gateways."""

import json

import pytest

from karox6.core.messages import Message
from karox6.providers.anthropic import AnthropicProvider
from karox6.providers.base import ModelRequest
from karox6.providers.gemini import GeminiProvider
from karox6.providers.openai_chat import OpenAIChatProvider
from karox6.providers.openai_responses import OpenAIResponsesProvider

MODELS = ("hard12-karox6", "deepseek-chat", "openrouter/acme/foo")


def request(model: str) -> ModelRequest:
    return ModelRequest(model, "sys", [Message("user", "hi")])


def expected_openai_chat(model: str) -> dict:
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
        ],
        "stream": True,
        "stream_options": {"include_usage": True},
    }


def expected_openai_responses(model: str) -> dict:
    return {
        "model": model,
        "input": [{"role": "user", "content": "hi"}],
        "stream": True,
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "instructions": "sys",
    }


def expected_anthropic(model: str) -> dict:
    return {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "hi",
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            }
        ],
        "max_tokens": 32000,
        "stream": True,
        "system": [{"type": "text", "text": "sys", "cache_control": {"type": "ephemeral"}}],
    }


def expected_gemini(_model: str) -> dict:
    return {
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
        "systemInstruction": {"parts": [{"text": "sys"}]},
    }


PROVIDERS = {
    "openai-chat": (
        OpenAIChatProvider,
        ("https://example.test/v1",),
        expected_openai_chat,
    ),
    "openai-responses": (
        OpenAIResponsesProvider,
        ("https://example.test/v1",),
        expected_openai_responses,
    ),
    "anthropic": (AnthropicProvider, ("https://example.test",), expected_anthropic),
    "gemini": (GeminiProvider, ("https://example.test",), expected_gemini),
}


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("kind", sorted(PROVIDERS))
def test_no_configured_effort_keeps_the_prepatch_request_body(kind, model):
    provider_type, args, expected = PROVIDERS[kind]
    body = provider_type(*args).build_body(request(model))
    assert json.dumps(body) == json.dumps(expected(model))


@pytest.mark.parametrize("canonical", [False, True])
def test_deepseek_thinking_toggle_is_only_for_deepseeks_own_api(canonical):
    provider = OpenAIChatProvider("https://example.test/v1")
    body = provider.build_body(
        ModelRequest(
            "deepseek-chat",
            "",
            [Message("user", "hi")],
            reasoning_effort="high",
            effort_is_canonical=canonical,
        )
    )
    assert body["reasoning_effort"] == "high"
    assert "thinking" not in body
    assert "reasoning" not in body

    routed = OpenAIChatProvider("https://openrouter.ai/api/v1").build_body(
        ModelRequest(
            "deepseek-chat",
            "",
            [Message("user", "hi")],
            reasoning_effort="high",
            effort_is_canonical=canonical,
        )
    )
    assert routed["reasoning"] == {"effort": "high"}
    assert "thinking" not in routed

    own = OpenAIChatProvider("https://api.deepseek.com/v1").build_body(
        ModelRequest(
            "deepseek-chat",
            "",
            [Message("user", "hi")],
            reasoning_effort="high",
            effort_is_canonical=canonical,
        )
    )
    assert own["reasoning_effort"] == "high"
    assert own["thinking"] == {"type": "enabled"}


@pytest.mark.parametrize("canonical", [False, True])
def test_openrouter_reasoning_object_is_only_for_openrouters_own_api(canonical):
    proxied = OpenAIChatProvider("https://litellm.example.test/v1").build_body(
        ModelRequest(
            "openrouter/acme/foo",
            "",
            [Message("user", "hi")],
            reasoning_effort="low",
            effort_is_canonical=canonical,
        )
    )
    assert proxied["reasoning_effort"] == "low"
    assert "reasoning" not in proxied

    own = OpenAIChatProvider("https://openrouter.ai/api/v1").build_body(
        ModelRequest(
            "openrouter/acme/foo",
            "",
            [Message("user", "hi")],
            reasoning_effort="low",
            effort_is_canonical=canonical,
        )
    )
    assert own["reasoning"] == {"effort": "low"}
    assert "reasoning_effort" not in own


@pytest.mark.parametrize(
    "base_url", ["https://api.z.ai/api/paas/v4", "https://open.bigmodel.cn/api/paas/v4"]
)
def test_glm_none_uses_the_thinking_toggle_on_zhipus_own_api(base_url):
    body = OpenAIChatProvider(base_url).build_body(
        ModelRequest("glm-5.2", "", [Message("user", "hi")], reasoning_effort="none")
    )
    assert body["thinking"] == {"type": "disabled"}
    assert "reasoning_effort" not in body


def test_glm_thinking_toggle_is_not_sent_through_a_third_party_gateway():
    body = OpenAIChatProvider("https://litellm.example.test/v1").build_body(
        ModelRequest("glm-5.2", "", [Message("user", "hi")], reasoning_effort="none")
    )
    assert body["reasoning_effort"] == "none"
    assert "thinking" not in body
