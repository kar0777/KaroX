"""Model providers. ``make_provider`` builds one from a kind name (adapters import lazily)."""

from __future__ import annotations

from typing import Any

from karox6.providers.base import Provider

OLLAMA_PORT = 11434
KINDS = ("openai-chat", "openai-responses", "anthropic", "gemini")


def is_local(base_url: str | None) -> bool:
    """A model server on this computer or in the same network: no proxy stands before it, and
    what KaroX asks early costs nothing."""
    import ipaddress
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(base_url or "")
        host, _port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return bool(host) and ("." not in host or host.endswith((".local", ".docker.internal")))


def _maybe_ollama(base_url: str | None) -> bool:
    return f":{OLLAMA_PORT}" in (base_url or "")


def make_provider(
    kind: str,
    *,
    base_url: str | None,
    api_key: str | None,
    timeout_s: float = 900.0,
    stream: bool = True,
    headers: dict[str, str] | None = None,
    window: int | None = None,
) -> Provider:
    extra: dict[str, Any] = {"headers": dict(headers or {})}
    if kind == "openai-chat" and (is_local(base_url) or _maybe_ollama(base_url)):
        from karox6.providers.local import LocalProvider

        return LocalProvider(
            base_url=str(base_url),
            api_key=api_key,
            timeout_s=timeout_s,
            stream=stream,
            wanted=window,
            **extra,
        )
    if kind == "openai-chat":
        from karox6.providers.openai_chat import OpenAIChatProvider

        return OpenAIChatProvider(
            base_url=base_url or "https://api.openai.com/v1",
            api_key=api_key,
            timeout_s=timeout_s,
            stream=stream,
            **extra,
        )
    if kind == "anthropic":
        from karox6.providers.anthropic import AnthropicProvider

        return AnthropicProvider(
            base_url or "https://api.anthropic.com", api_key, timeout_s, stream, **extra
        )
    if kind == "gemini":
        from karox6.providers.gemini import GeminiProvider

        return GeminiProvider(
            base_url or "https://generativelanguage.googleapis.com",
            api_key,
            timeout_s,
            stream,
            **extra,
        )
    if kind == "openai-responses":
        from karox6.providers.openai_responses import OpenAIResponsesProvider

        return OpenAIResponsesProvider(
            base_url or "https://api.openai.com/v1", api_key, timeout_s, stream, **extra
        )
    raise ValueError(f"provider kind {kind!r} is not available yet (known: {', '.join(KINDS)})")
