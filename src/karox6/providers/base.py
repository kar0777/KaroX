"""Provider contract shared by every model adapter.

An adapter turns a :class:`ModelRequest` into one HTTP call (streaming where the
API supports it) and returns one assistant :class:`Message` plus usage. Adapters
are thin: no prompt logic, no retries of their own — retries live in
:func:`complete_with_retry` so every provider behaves the same.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, Protocol

from karox6.addresses import is_local
from karox6.core.messages import Message, ToolCall, Usage

if TYPE_CHECKING:
    import httpx

ErrorCode = Literal[
    "rate_limit",
    "server",
    "timeout",
    "transport",
    "empty_response",
    "context_window",
    "auth",
    "quota",  # balance or daily allowance used up: waiting does not help
    "bad_request",
    "cancelled",
]


class ProviderError(Exception):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
        unreached: bool = False,
        usage: Usage | None = None,
    ) -> None:
        super().__init__(message)
        self.code: ErrorCode = code
        self.status = status
        self.retry_after = retry_after
        self.unreached = unreached  # no connection was made: the server got nothing
        self.usage = usage  # what it cost all the same

    def __str__(self) -> str:
        status = f" (HTTP {self.status})" if self.status else ""
        return f"{self.code}{status}: {self.args[0]}"


def empty_reply(usage: Usage) -> ProviderError:
    text = "the model returned no text and no tool calls"
    return ProviderError("empty_response", text, usage=usage)


@dataclass(slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(slots=True)
class ModelRequest:
    model: str
    system: str
    messages: list[Message]
    tools: list[ToolSpec] = field(default_factory=list)
    max_output_tokens: int | None = None
    temperature: float | None = None
    reasoning_effort: str | None = None
    extra_body: dict[str, Any] = field(default_factory=dict)
    effort_is_canonical: bool = False
    # A person answers between the requests, often after minutes: ask for the longer cache
    # lifetime where one can be had.
    pauses: bool = False
    cache_key: str = ""  # the conversation, for servers that route by such a key


@dataclass(slots=True)
class ModelResponse:
    message: Message  # role == "assistant"
    usage: Usage
    finish_reason: str  # normalized: stop | tool_calls | length | content_filter | other
    model: str | None = None
    # What the server said about how the reply ended beyond finish_reason (a gateway's
    # own check, the raw reason, the stop token): kept in the session for diagnosis.
    provider_notes: dict[str, Any] = field(default_factory=dict)

    @property
    def flagged(self) -> str:
        """The server's own word that this reply is broken though it ended normally:
        ReformBoss's response_error.format_error (None on a good reply, set on one
        it found broken). Empty when the server said nothing of the kind."""
        error = self.provider_notes.get("response_error")
        if isinstance(error, dict) and error.get("format_error"):
            return str(error["format_error"])[:80]
        return ""


@dataclass(slots=True)
class Delta:
    kind: Literal["text", "reasoning"]
    text: str


DeltaCallback = Callable[[Delta], None]


class Provider(Protocol):
    name: str

    async def complete(
        self, request: ModelRequest, on_delta: DeltaCallback | None = None
    ) -> ModelResponse: ...

    async def aclose(self) -> None: ...


class HttpClient:
    """The connection pool of a provider: opened by its first request, kept for the next."""

    base_url: str
    timeout_s: float
    _client: httpx.AsyncClient | None

    def _proxied(self) -> bool:
        """Whether a proxy set on this computer stands between KaroX and the server."""
        return not (self.base_url.startswith("http://") and is_local(self.base_url))

    def _open(self) -> httpx.AsyncClient:
        import httpx

        timeout = httpx.Timeout(self.timeout_s, connect=30.0)
        return httpx.AsyncClient(timeout=timeout, trust_env=self._proxied())

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = self._open()
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


RetryCallback = Callable[[int, float, ProviderError], Awaitable[None] | None]


_ODD = re.compile(r"[^A-Za-z0-9_-]")


def portable_calls(
    messages: list[Message], *, own_ids: bool = False, longest_id: int = 64
) -> list[Message]:
    """The conversation with tool calls every server takes; the messages stay as they are.

    One reply can hold what a server refuses in every later request, for good: arguments
    that are not a JSON object (vLLM and SGLang parse them again), a tool name with a dot
    or a space, or, after a change of model, ids of another provider: Claude takes neither
    Kimi's ``functions.bash:0`` nor an id used twice. ``own_ids`` leaves the server its own
    ids (Kimi wants them back); they are then only told apart within one reply.

    Ids are given in the order of the calls, so a longer conversation begins with the same
    ones and the provider's cache holds."""
    out: list[Message] = []
    used: set[str] = set()
    waiting: list[tuple[str, str]] = []  # (id in the history, id sent) without a result yet
    for message in messages:
        sent = message
        if message.role == "tool":
            pair = next((p for p in waiting if p[0] == (message.tool_call_id or "")), None)
            if pair is not None:
                waiting.remove(pair)
                if pair[1] != message.tool_call_id:
                    sent = replace(message, tool_call_id=pair[1])
        elif message.tool_calls:
            if own_ids:
                used = set()
            calls = [_portable(call, used, own_ids, longest_id) for call in message.tool_calls]
            waiting = [(a.id, b.id) for a, b in zip(message.tool_calls, calls, strict=True)]
            if calls != message.tool_calls:
                sent = replace(message, tool_calls=calls)
        out.append(sent)
    return out


def _portable(call: ToolCall, used: set[str], own_id: bool, longest_id: int) -> ToolCall:
    return replace(
        call,
        id=_free_id(call.id if own_id else _ODD.sub("_", call.id), used, longest_id),
        name=_ODD.sub("_", call.name)[:128] or "unknown",
        arguments=call.arguments if _is_object(call.arguments) else "{}",
    )


def _free_id(wanted: str, used: set[str], longest: int) -> str:
    base = wanted or "call"
    found, n = base[:longest], 1
    while found in used:
        n += 1
        found = f"{base[: longest - len(str(n)) - 1]}_{n}"
    used.add(found)
    return found


def _is_object(arguments: str) -> bool:
    try:
        return isinstance(json.loads(arguments), dict)
    except (ValueError, TypeError, RecursionError):
        return False


def is_empty(message: Message) -> bool:
    return not message.content.strip() and not message.tool_calls


STREAM_IDLE_S = 300.0


def network_error(exc: httpx.TransportError) -> ProviderError:
    import httpx

    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
        return ProviderError("transport", f"connection failed: {exc!r}", unreached=True)
    if isinstance(exc, httpx.TimeoutException):
        return ProviderError("timeout", f"request timed out: {exc!r}")
    return ProviderError("transport", f"connection failed: {exc!r}")


class StreamStalled(ProviderError):
    """The reply's stream went silent after its text or tool calls had started."""

    def __init__(self, idle_s: float) -> None:
        super().__init__("timeout", f"the reply stream stalled: no data for {idle_s:.0f} s")


async def stream_lines(
    response: Any, idle_s: float | None, flowing: Callable[[], bool]
) -> AsyncIterator[str]:
    """The lines of a streamed HTTP response. Once the answer itself is flowing
    (``flowing()``: text or tool-call tokens have arrived), a silence of ``idle_s``
    seconds raises :class:`StreamStalled`, which the retry policy treats as a timeout:
    a connection that died without a reset (a sleeping laptop, a dropped NAT entry) no
    longer hangs for the whole request timeout. Before that point the model may be
    thinking without sending anything, so only the request timeout applies. Keep-alive
    lines (SSE comments, pings, blank separators) do not count as progress: a server that
    pings every 30 s while the answer is stuck still stalls after ``idle_s``."""
    lines = sse_lines(response.aiter_text()).__aiter__()
    quiet_since: float | None = None
    while True:
        try:
            if idle_s and flowing():
                if quiet_since is None:
                    quiet_since = time.monotonic()
                left = idle_s - (time.monotonic() - quiet_since)
                if left <= 0:
                    raise TimeoutError
                async with asyncio.timeout(left):
                    line = await anext(lines)
            else:
                quiet_since = None
                line = await anext(lines)
        except StopAsyncIteration:
            return
        except TimeoutError:
            raise StreamStalled(idle_s or 0.0) from None
        if not _keep_alive(line):
            quiet_since = None
        yield line


async def sse_lines(chunks: AsyncIterator[str]) -> AsyncIterator[str]:
    """Lines as SSE defines them: ended by CRLF, LF or CR only. ``aiter_lines`` splits
    like ``str.splitlines``, also at U+2028, U+2029, U+0085 and other separators that a
    server may legally leave unescaped inside a JSON string; one such character in the
    model's output cut the event in two and every retry failed the same way."""
    buffer = ""
    async for chunk in chunks:
        buffer += chunk
        start = 0
        while (end := _EOL.search(buffer, start)) is not None:
            if end.group() == "\r" and end.end() == len(buffer):
                break  # a CR that ends the chunk may be the first half of a CRLF
            yield buffer[start : end.start()]
            start = end.end()
        buffer = buffer[start:]
    if buffer:
        yield buffer.rstrip("\r")


_EOL = re.compile(r"\r\n|\n|\r")
_PING_DATA = re.compile(r'^data:\s*\{\s*"type"\s*:\s*"ping"\s*\}$')


def _keep_alive(line: str) -> bool:
    """An SSE line that carries no part of the answer: blank, a comment, an event name
    (its data line follows) or a ping event."""
    text = line.strip()
    return (
        not text
        or text.startswith(":")
        or text.startswith("event:")
        or bool(_PING_DATA.match(text))
    )


def json_post(body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    """``content`` and ``headers`` of a JSON request. What JSON or UTF-8 cannot carry
    (half an emoji in a pasted text or a tool argument, NaN in arguments a model wrote)
    is replaced: it sits in the conversation, so every later request failed on it too."""

    def dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    try:
        text = dump(body)
    except ValueError:
        text = dump(_finite(body))
    try:
        content = text.encode("utf-8")
    except UnicodeEncodeError:  # two halves next to each other are one character
        whole = text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
        content = whole.encode("utf-8")
    if not any(name.lower() == "content-type" for name in headers):
        headers = {"Content-Type": "application/json", **headers}
    return {"content": content, "headers": headers}


def _finite(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_finite(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value
