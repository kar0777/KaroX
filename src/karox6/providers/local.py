"""A model server on this computer or in the same network: Ollama, LM Studio, llama.cpp, vLLM.

Their windows are small and set by whoever started the server, not by the model, so KaroX asks
the server itself. Without that it took a 4,096 token window for one of 400,000."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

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

ASK_TIMEOUT_S = 5.0
TIGHT = 12_000  # below this a file or two fill the window


@dataclass
class LocalProvider(OpenAIChatProvider):
    wanted: int | None = None  # the window the user asked for
    window: int | None = None  # what the server gives the model
    tip: str = ""  # for the user, said once
    _asked: str | None = None
    _loading: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _ollama: ollama.OllamaModel | None = field(default=None, repr=False)

    def _proxied(self) -> bool:
        return not self.base_url.startswith("http://")

    async def _attempt(
        self, request: ModelRequest, on_delta: DeltaCallback | None = None
    ) -> ModelResponse:
        import httpx

        await self.load(request.model)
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
        import httpx

        async with self._loading:
            if self._asked == model:
                return
            try:
                await self._ask(model)
            except httpx.TransportError as exc:
                raise network_error(exc) from exc
            self._asked = model

    async def _ask(self, model: str) -> None:
        """Which server this is and how large a window it gives ``model``."""
        root = self.base_url.rstrip("/").removesuffix("/v1")
        self._ollama = None
        if "version" in await self._get(root + "/api/version"):
            self._ollama = await ollama.prepare(self._http(), root, model, self.wanted)
            self.window = self._ollama.window
        else:
            self.window = await self._window(root, model)
        if self.window and self.window < TIGHT:
            self.tip = f"{model} has a window of only {self.window:,} tokens here. " + (
                "There is no memory for more: a smaller model will work better."
                if self._ollama
                else "Start it with 16,000 or more (32,000 is better): Context Length in LM "
                "Studio, -c 32768 in llama.cpp."
            )

    async def _window(self, root: str, model: str) -> int | None:
        for entry in _rows((await self._get(root + "/api/v0/models")).get("data")):  # LM Studio
            if entry.get("id") == model and entry.get("loaded_context_length"):
                return _size(entry["loaded_context_length"])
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

        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        try:
            reply = await self._http().get(url, headers=headers, timeout=ASK_TIMEOUT_S)
            data = reply.json() if reply.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    async def _native(
        self, request: ModelRequest, served: ollama.OllamaModel, on_delta: DeltaCallback | None
    ) -> ModelResponse:
        body = self.build_body(request)
        native = ollama.native_body(body, served)
        acc = Accumulator()
        async with self._http().stream(
            "POST", served.root + "/api/chat", **json_post(native, dict(self.headers))
        ) as reply:
            if reply.status_code >= 400:
                await reply.aread()
                raise http_error(reply.status_code, reply.text, reply.headers)
            async for line in stream_lines(reply, self.stream_idle_s, lambda: acc.flowing):
                if line.strip():
                    acc.feed_chunk(ollama.as_chunk(json.loads(line), len(acc.calls)), on_delta)
        if acc.finish_reason is None:
            raise ProviderError("transport", "stream ended before the response finished")
        return self._finished(acc, body, request)


def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _size(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None
