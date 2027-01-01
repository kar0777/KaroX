"""Stand-ins for the model servers people run at home."""

import asyncio
import json

import httpx

from karox6.core.messages import Message
from karox6.providers import make_provider
from karox6.providers.base import ModelRequest
from karox6.providers.local import LocalProvider

URL = "http://127.0.0.1:11434/v1"
CARD = 8_000_000_000


class Ollama:
    """/api of an Ollama whose model takes ``fits`` tokens on the graphics card; ``beside``:
    the share of it that is then left in the computer's memory."""

    def __init__(
        self, fits=200_000, memory=1_000_000, most=262_144, parameters="", running=0, *, beside=0.1
    ):
        self.beside = beside
        self.fits, self.memory, self.most, self.parameters = fits, memory, most, parameters
        self.window, self.loads, self.chats = running, [], []
        self.reply = [{"message": {"content": "Hello"}}, {"done": True, "done_reason": "stop"}]

    def __call__(self, request):
        path = request.url.path
        body = json.loads(request.content or b"{}")
        if path == "/api/version":
            return httpx.Response(200, json={"version": "0.40.26"})
        if path == "/api/show":
            return httpx.Response(200, json=self._about())
        if path == "/api/ps":
            return httpx.Response(200, json={"models": self._running()})
        if path == "/api/generate":
            wanted = body["options"]["num_ctx"]
            self.loads.append(wanted)
            if wanted > self.memory:
                error = "model requires more system memory (9 GiB) than is available (4 GiB)"
                return httpx.Response(500, json={"error": error})
            self.window = wanted
            return httpx.Response(200, json={"done": True})
        assert path == "/api/chat", path
        self.chats.append(body)
        return httpx.Response(200, text="".join(json.dumps(x) + "\n" for x in self.reply))

    def _about(self):
        return {
            "parameters": self.parameters,
            "model_info": {"qwen35.context_length": self.most},
            "capabilities": ["completion", "tools", "thinking"],
            "thinking": {"values": [False, True], "default": True},
        }

    def _running(self):
        if not self.window:
            return []
        on_card = CARD if self.window <= self.fits else int(CARD * (1 - self.beside))
        size = {"size": CARD, "size_vram": on_card}
        return [{"name": "m:latest", "context_length": self.window, **size}]


def ask(server, wanted=None, **request):
    provider = make_provider("openai-chat", base_url=URL, api_key=None, window=wanted)
    assert isinstance(provider, LocalProvider)
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    request.setdefault("messages", [Message("user", "hi")])
    reply = asyncio.run(provider.complete(ModelRequest(model="m", system="s", **request)))
    return provider, reply


def plain_server(pages):
    def answer(request):
        if request.url.path == "/v1/chat/completions":
            done = {"message": {"role": "assistant", "content": "Hi"}, "finish_reason": "stop"}
            return httpx.Response(200, json={"choices": [done]})
        page = pages.get(request.url.path)
        return httpx.Response(200 if page else 404, json=page or {})

    return answer


def plain(model):
    return ModelRequest(model=model, system="", messages=[Message("user", "hi")])
