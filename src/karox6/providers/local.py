"""A model server on this computer or in the same network: Ollama, LM Studio, llama.cpp, vLLM.

Their windows are small and set by whoever started the server, not by the model, so KaroX asks
the server itself. Without that it took a 4,096 token window for one of 400,000."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from karox6.providers import lm_studio, ollama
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
TIGHT = 12_000  # below this a file or two fill the window


@dataclass
class LocalProvider(OpenAIChatProvider):
    wanted: int | None = None  # the window the user asked for
    window: int | None = None  # what the server gives the model
    tip: str = ""  # for the user, said once
    _asked: str | None = None
    _cloudy: bool = False  # by the model's name, until the server has answered
    _loading: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    _ollama: ollama.OllamaModel | None = field(default=None, repr=False)
    _lm_studio: bool = False
    _starting: asyncio.Task[int | None] | None = field(default=None, repr=False)
    _missed: bool = False  # a page that did not come

    @property
    def away(self) -> bool:
        """The server passes the model's requests on to a service that counts them."""
        return self._ollama.away if self._ollama else self._cloudy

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
            # Left by a cancelled wait (/new): the server is asked after it.
            if self._starting is not None and not self._starting.done():
                await asyncio.wait({self._starting})
            known = self._asked == model
            if known and not self._lm_studio:
                return
            try:
                if known:  # it puts a model away after a while and loads it its own way
                    await self._look_again(model)
                    return
                self._asked = None  # until all of it worked
                self._cloudy = model.endswith(ollama.CLOUD)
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

        root = self._root
        self._ollama, self.window, sure = None, None, True
        self._lm_studio = self._missed = False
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
        elif entry := await self._in_lm_studio(root, model):
            self._lm_studio = True
            self.window = await self._lm_window(root, entry)
            sure = self.window is not None
        else:
            self.window = await self._window(root, model)
            sure = sure and (self.window is not None or not self._missed)
        self._advise(model)
        return sure

    async def _look_again(self, model: str) -> None:
        entry = await self._in_lm_studio(self._root, model)
        window = await self._lm_window(self._root, entry) if entry else None
        if window and window != self.window:
            self.window = window
            self._advise(model)

    async def _lm_window(self, root: str, entry: dict[str, Any]) -> int | None:
        if entry.get("state") != "not-loaded":
            return _size(entry.get("loaded_context_length"))
        load = lm_studio.load(self._http(), root, entry, self.wanted)
        self._starting = asyncio.create_task(load)
        # With nobody waiting any more, its failure is no news.
        self._starting.add_done_callback(lambda task: task.cancelled() or task.exception())
        return await asyncio.shield(self._starting)

    @property
    def _root(self) -> str:
        return self.base_url.rstrip("/").removesuffix("/v1")

    def _advise(self, model: str) -> None:
        self.tip = ""
        if self.window and self.window < TIGHT:
            self.tip = f"{model} has a window of only {self.window:,} tokens here. " + (
                "There is no memory for more: a smaller model will work better."
                if self._ollama
                else "Start it with 16,000 or more (32,000 is better): Context Length in LM "
                "Studio, -c 32768 in llama.cpp."
            )

    async def _in_lm_studio(self, root: str, model: str) -> dict[str, Any] | None:
        rows = _rows((await self._get(root + "/api/v0/models")).get("data"))
        return next((entry for entry in rows if entry.get("id") == model), None)

    async def _window(self, root: str, model: str) -> int | None:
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
            reply = await self._http().get(url, timeout=ASK_TIMEOUT_S)
            self._missed |= reply.status_code >= 500
            return _page(reply)
        except httpx.HTTPError:
            self._missed = True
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
