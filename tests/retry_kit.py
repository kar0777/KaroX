"""A small request for the retry tests."""

from __future__ import annotations

from karox6.core.messages import Message
from karox6.providers.base import ModelRequest


def request():
    return ModelRequest("model", "system", [Message("user", "hello")])
