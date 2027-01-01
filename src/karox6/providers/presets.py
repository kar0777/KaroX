"""The providers the setup offers by name."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Preset:
    label: str
    name: str  # the saved provider's name ("" = from the URL)
    provider: str
    base_url: str
    model: str  # "" = ask
    key_url: str = ""  # where to get a key ("" = not known)
    keyless: bool = False  # a server on this computer: no key to ask for


PRESETS = (
    Preset(
        "ReformBoss - DeepSeek V4.1 Flash",
        "reformboss",
        "openai-chat",
        "https://api.reformboss.com/v1",
        "deepseek-v4.1-flash-1017",
    ),
    Preset(
        "DeepSeek (official API)",
        "deepseek",
        "openai-chat",
        "https://api.deepseek.com/v1",
        "deepseek-chat",
        "https://platform.deepseek.com/api_keys",
    ),
    Preset(
        "OpenAI",
        "openai",
        "openai-chat",
        "https://api.openai.com/v1",
        "",
        "https://platform.openai.com/api-keys",
    ),
    Preset(
        "OpenRouter",
        "openrouter",
        "openai-chat",
        "https://openrouter.ai/api/v1",
        "",
        "https://openrouter.ai/keys",
    ),
    Preset(
        "Mistral",
        "mistral",
        "openai-chat",
        "https://api.mistral.ai/v1",
        "",
        "https://console.mistral.ai/api-keys",
    ),
    Preset(
        "Anthropic",
        "anthropic",
        "anthropic",
        "https://api.anthropic.com",
        "",
        "https://console.anthropic.com/settings/keys",
    ),
    Preset(
        "Google Gemini",
        "gemini",
        "gemini",
        "https://generativelanguage.googleapis.com",
        "",
        "https://aistudio.google.com/apikey",
    ),
    Preset(
        "Ollama on this computer (no key)",
        "ollama",
        "openai-chat",
        "http://127.0.0.1:11434/v1",
        "",
        keyless=True,
    ),
    Preset("Other OpenAI-compatible server", "", "openai-chat", "", ""),
)
