"""What a model server's error means, whatever the protocol."""

from __future__ import annotations

import re
from typing import Any

from karox6.providers.base import ErrorCode, ProviderError
from karox6.providers.retry import retry_after_seconds

_TOO_LONG = (  # overflow in the words of one provider each; clear in any answer
    "prompt is too long",  # Anthropic: prompt is too long: N tokens > M maximum
    "exceed context limit",  # Anthropic: input length and `max_tokens` exceed context limit
    "exceeds the maximum number of tokens",  # Gemini: The input token count (N) exceeds ...
    "maximum prompt length",  # xAI: This model's maximum prompt length is N but ...
    "exceeds the available context size",  # llama.cpp server
    "prompt exceeds max length",  # Z.ai (code 1261)
    "exceeded model token limit",  # Moonshot
    "range of input length should be",  # Alibaba: ... should be [1, N]
    "reduce the length of the messages",  # Groq
    "tokens exceed the configured limit",  # OpenAI: Input tokens exceed the configured ...
)
_TOO_LONG_RX = re.compile(r"prompt token count of \d+ exceeds the limit")  # GitHub Copilot
_CONTEXT_HINTS = (
    *_TOO_LONG,
    "context length",
    "context_length",
    "maximum context",
    "too many tokens",
    "context window",
    "input is too long",  # Bedrock: Input is too long for requested model.
)
# In a 5xx body only explicit overflow wording counts ("failed to load context window
# configuration" is a gateway fault to retry, not an overflow).
_OVERFLOW_HINTS = (
    *_TOO_LONG,
    "context_length_exceeded",
    "maximum context",
    "too many tokens",
    "exceeds the context",
    "exceed the context",
    "context length exceeded",
)
# A 429/402 that means "out of money or allowance", not "too fast": retrying for minutes
# only hides the reason from the user.
_QUOTA_HINTS = (
    "insufficient_quota",
    "insufficient balance",
    "insufficient_balance",
    "exceeded your current quota",
    "quota exceeded",
    "daily_usage_exceeded",
    "billing",
    "top up your balance",
    "credit balance is too low",
    # an allowance per day: minutes of waiting do not bring it back
    "daily limit",
    "daily quota",
    "per day",
    "per-day",
    "дневной лимит",
    "суточный лимит",
)
# A "quota" refusal that names a short wait is a per-minute window in quota wording
# (Gemini's free tier: "You exceeded your current quota ... Please retry in 23s").
QUOTA_SHORT_WAIT_S = 120.0


def body_error(err: Any) -> ProviderError:
    """An error sent where the reply should be."""
    message = err.get("message") if isinstance(err, dict) else str(err)
    code = err.get("code") if isinstance(err, dict) else None
    kind = err.get("type") if isinstance(err, dict) else None
    labels = [str(x) for x in (code, kind) if x is not None and not str(x).isdigit()]
    return http_error(sse_error_status(code, kind), ": ".join([*labels, str(message)]), {})


def sse_error_status(code: Any, kind: Any) -> int:
    """HTTP-like status for an error sent inside the stream; its code is often a string
    ("rate_limit_exceeded", "context_length_exceeded") rather than a number."""
    if str(code).isdigit() and 400 <= int(str(code)) < 600:
        return int(str(code))  # (Z.ai's own numbers, 1261 or 1302, are no HTTP status)
    label = f"{code} {kind}".lower()
    if "rate" in label or "quota" in label:
        return 429
    if any(hint in label for hint in _CONTEXT_HINTS) or "context" in label:
        return 400
    if "overload" in label:
        return 529
    return 500


def http_error(status: int, text: str, headers: Any) -> ProviderError:
    snippet = " ".join(text.split())[:500]
    retry_after = retry_after_seconds(headers, text)
    code = _error_code(status, snippet.lower(), text, retry_after)
    return ProviderError(code, snippet or f"HTTP {status}", status=status, retry_after=retry_after)


def _error_code(status: int, lowered: str, text: str, retry_after: float | None) -> ErrorCode:
    # A gateway may wrap the reason deep in its own text. (Only the clear words are looked
    # for there: a server may also echo the request, which can speak of anything.)
    deep = " ".join(text[:5_000].lower().split())
    too_long = _TOO_LONG_RX.search(deep) is not None or any(hint in deep for hint in _TOO_LONG)
    if status in (402, 429) and any(hint in lowered for hint in _QUOTA_HINTS):
        short = retry_after is not None and retry_after <= QUOTA_SHORT_WAIT_S
        return "rate_limit" if status == 429 and short else "quota"
    if status == 429:
        return "rate_limit"
    if status in (401, 403):
        return "auth"
    if status in (408, 504):
        return "timeout"
    return _context_or_server_error(status, lowered, too_long)


def _context_or_server_error(status: int, lowered: str, too_long: bool) -> ErrorCode:
    if status >= 500:
        # Gateways wrap an upstream context overflow in a 500/502; retrying the same
        # oversized request cannot succeed.
        if too_long or any(hint in lowered for hint in _OVERFLOW_HINTS):
            return "context_window"
        return "server"
    if status == 409:
        return "server"
    if too_long or any(hint in lowered for hint in _CONTEXT_HINTS):
        return "context_window"
    return "bad_request"
