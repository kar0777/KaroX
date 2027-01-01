"""A model server on this computer or in the same network: Ollama, LM Studio, llama.cpp, vLLM.

Their windows are small and set by whoever started the server, not by the model, so KaroX asks
the server itself. Without that it took a 4,096 token window for one of 400,000."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from karox6.core.messages import Message
from karox6.providers import ollama
from karox6.providers.base import (
    DeltaCallback,
    ModelRequest,
    ModelResponse,
    ProviderError,
    json_post,
    network_error,
    stream_lines,
)
from karox6.providers.openai_chat import OpenAIChatProvider
from karox6.providers.openai_errors import http_error
from karox6.providers.openai_stream import Accumulator

if TYPE_CHECKING:
    import httpx

ASK_TIMEOUT_S = 5.0
NOT_LOADED = 0  # LM Studio loads a model with the first request
TIGHT = 12_000  # below this a file or two fill the window


@dataclass
class LocalProvider(OpenAIChatProvider):
    wanted: int | None = None  # the window the user asked for
    window: int | None = None  # what the server gives the model
    tip: str = ""  # for the user, said once
    _asked: str | None = None
    _loading: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _ollama: ollama.OllamaModel | None = field(default=None, repr=False)

    @property
    def away(self) -> bool:
        """The server passes the model's requests on to a service that counts them."""
        return self._ollama is not None and self._ollama.away

    async def _attempt(
        self, request: ModelRequest, on_delta: DeltaCallback | None = None
    ) -> ModelResponse:
        import httpx

        await self.load(request.model)
        request = replace(request, messages=_in_one_turn(request.messages))
        if self._ollama is None:
            return await OpenAIChatProvider._attempt(self, request, on_delta)
        try:
            return await self._native(request, self._ollama, on_delta)
        except httpx.TransportError as exc:
            raise network_error(exc) from exc
        except json.JSONDecodeError as exc:
            raise ProviderError("server", f"invalid JSON from server: {exc}") from exc

    async def load(self, model: str) -> None:
        """Have the server get ``model`` ready, once (chat_ahead does it early)."""
        async with self._loading:
            # The import and the certificates take a tenth of a second: not while someone types.
            # (Kept here and not by the thread, which a cancelled load() leaves running.)
            if self._client is None:
                self._client = await asyncio.to_thread(self._open)
            import httpx

            http = self._client
            http.headers.update(self.headers)
            if self.api_key:  # a server behind a gateway, or llama.cpp with --api-key
                http.headers["Authorization"] = f"Bearer {self.api_key}"
            if self._asked == model:
                return
            self._asked = None  # until all of it worked
            try:
                sure = await self._ask(model)
            except httpx.TransportError as exc:
                raise network_error(exc) from exc
            except json.JSONDecodeError as exc:
                raise ProviderError("server", f"invalid JSON from server: {exc}") from exc
            self._asked = model if sure else None

    async def _ask(self, model: str) -> bool:
        """Which server this is and how large a window it gives ``model``; False when it could
        not say yet (busy, no key, model not loaded), to ask again with the next request."""
        import httpx

        root = self.base_url.rstrip("/").removesuffix("/v1")
        self._ollama, self.window, sure = None, None, True
        try:
            reply = await self._http().get(root + "/api/version", timeout=ASK_TIMEOUT_S)
            is_ollama = "version" in _page(reply)
            sure = reply.status_code not in (401, 403) and reply.status_code < 500
        except httpx.ConnectError:
            raise
        except httpx.TransportError:
            is_ollama = sure = False
        if is_ollama:
            self._ollama = await ollama.prepare(self._http(), root, model, self.wanted)
            self.window = self._ollama.window
        else:
            window = await self._window(root, model)
            self.window, sure = window or None, sure and window != NOT_LOADED
        self._advise(model)
        return sure

    def _advise(self, model: str) -> None:
        self.tip = ""
        if self.window and self.window < TIGHT:
            self.tip = f"{model} has a window of only {self.window:,} tokens here. " + (
                "There is no memory for more: a smaller model will work better."
                if self._ollama
                else "Start it with 16,000 or more (32,000 is better): Context Length in LM "
                "Studio, -c 32768 in llama.cpp."
            )

    async def _window(self, root: str, model: str) -> int | None:
        for entry in _rows((await self._get(root + "/api/v0/models")).get("data")):  # LM Studio
            if entry.get("id") == model:
                return _size(entry.get("loaded_context_length")) or NOT_LOADED
        props = (await self._get(root + "/props")).get("default_generation_settings")  # llama.cpp
        if isinstance(props, dict) and _size(props.get("n_ctx")):
            return _size(props["n_ctx"])
        for entry in _rows((await self._get(self.base_url.rstrip("/") + "/models")).get("data")):
            if entry.get("id") == model:  # vLLM
                return _size(entry.get("max_model_len"))
        return None

    async def _get(self, url: str) -> dict[str, Any]:
        """What the server says there; nothing when it has no such page."""
        import httpx

        try:
            return _page(await self._http().get(url, timeout=ASK_TIMEOUT_S))
        except httpx.HTTPError:
            return {}

    async def _native(
        self, request: ModelRequest, served: ollama.OllamaModel, on_delta: DeltaCallback | None
    ) -> ModelResponse:
        body = self.build_body(request)
        native = ollama.native_body(body, served)
        native.update({k: v for k, v in request.extra_body.items() if k in ollama.OWN_FIELDS})
        acc = Accumulator()
        async with self._http().stream(
            "POST", served.root + "/api/chat", **json_post(native, {})
        ) as reply:
            if reply.status_code >= 400:
                await reply.aread()
                raise http_error(reply.status_code, reply.text, reply.headers)
            async for line in stream_lines(reply, self.stream_idle_s, lambda: acc.flowing):
                if line.strip():
                    acc.feed_chunk(ollama.as_chunk(json.loads(line), len(acc.calls)), on_delta)
                if acc.finish_reason is not None:
                    break  # all of it is here, whatever becomes of the connection
        if acc.finish_reason is None:
            raise ProviderError("transport", "stream ended before the response finished")
        return self._finished(acc, body, request)


def _in_one_turn(messages: list[Message]) -> list[Message]:
    """What KaroX itself says after a tool result becomes part of that result.

    As a message of the user it begins a new turn, and the templates of Qwen and others then
    drop the reasoning of the turn before: the request no longer begins like the last one and
    the model reads the whole conversation again. Measured for a checkpoint of 8,000 tokens
    on four processor cores: 170 to 430 seconds of reading."""
    out: list[Message] = []
    for m in messages:
        ours = m.role == "user" and m.meta.get("kind") and not m.images
        if ours and out and out[-1].role == "tool":
            out[-1] = replace(out[-1], content=f"{out[-1].content}\n\n{m.content}")
        else:
            out.append(m)
    return out


def _page(reply: httpx.Response) -> dict[str, Any]:
    try:
        data = reply.json() if reply.status_code == 200 else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _size(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
