"""A model in LM Studio that nobody has loaded yet."""

import asyncio
import json

import httpx
import pytest

from karox6.providers import make_provider
from local_kit import URL, ask, plain, plain_server

FULL = {"error": {"type": "model_load_failed", "message": "insufficient system resources"}}
ODD_KEY = {"error": {"code": "unrecognized_keys"}}


class LmStudio:
    """As LM Studio 0.4 answers; ``fits``: the largest window its memory holds."""

    def __init__(self, fits=1_000_000, *, loaded=None, most=262_144, old=False):
        self.entry = {"id": "m", "state": "not-loaded", "max_context_length": most}
        if loaded:
            self.entry |= {"state": "loaded", "loaded_context_length": loaded}
        self.fits, self.old, self.loads = fits, old, []

    def __call__(self, request):
        if request.url.path != "/api/v1/models/load":
            return plain_server({"/api/v0/models": {"data": [self.entry]}})(request)
        body = json.loads(request.content)
        if self.old and "ttl_seconds" in body:
            return httpx.Response(400, json=ODD_KEY)
        self.loads.append(body["context_length"])
        if body["context_length"] > self.fits:
            return httpx.Response(500, json=FULL)
        self.entry |= {"state": "loaded", "loaded_context_length": body["context_length"]}
        return httpx.Response(200, json={"instance_id": "m", "status": "loaded"})


@pytest.mark.parametrize(
    ("server", "wanted", "loads"),
    [
        (LmStudio(), None, [32_768]),
        (LmStudio(fits=10_000), None, [32_768, 16_384, 8_192]),
        (LmStudio(), 50_000, [50_000]),
        (LmStudio(most=20_000), None, [20_000]),
        (LmStudio(loaded=8_192), None, []),  # by the user: a second copy would not help
    ],
)
def test_a_model_gets_a_window_an_agent_can_work_in(server, wanted, loads):
    provider, reply = ask(server, wanted)
    assert reply.message.content == "Hi"
    assert server.loads == loads
    assert provider.window == server.entry["loaded_context_length"]
    assert bool(provider.tip) == (provider.window == 8_192)


def test_a_model_put_away_meanwhile_is_loaded_with_the_same_window():
    server = LmStudio()
    provider, _ = ask(server)
    asyncio.run(provider.complete(plain("m")))
    assert server.loads == [32_768]
    server.entry = {"id": "m", "state": "not-loaded"}
    asyncio.run(provider.complete(plain("m")))
    assert server.loads == [32_768, 32_768]


def test_no_room_at_all_leaves_it_to_the_first_request():
    provider, reply = ask(LmStudio(fits=0))
    assert (provider.window, reply.message.content) == (None, "Hi")


@pytest.mark.parametrize("server", [LmStudio(old=True), LmStudio(loaded=1)])
def test_without_a_time_limit_or_a_size_nothing_is_loaded(server):
    """It would stay in the memory for good, or be there twice."""
    if not server.old:
        del server.entry["loaded_context_length"]
    provider, _ = ask(server)
    assert (provider.window, server.loads) == (None, [])


def test_a_page_that_does_not_come_changes_nothing():
    server, gone = LmStudio(loaded=8_192), []

    def answer(request):
        if gone and request.url.path == "/api/v0/models":
            raise httpx.ReadTimeout("slow")
        return server(request)

    provider, _ = ask(answer)
    provider.tip = ""  # it was said
    gone.append(1)
    asyncio.run(provider.complete(plain("m")))
    assert (provider.window, provider.tip) == (8_192, "")
    gone.clear()
    asyncio.run(provider.complete(plain("m")))
    assert (provider.window, provider.tip) == (8_192, "")


def test_a_cancelled_wait_does_not_load_the_model_twice():
    server = LmStudio()

    async def slow(request):
        reply = server(request)
        if request.url.path == "/api/v1/models/load":
            await asyncio.sleep(0.2)
        elif request.url.path == "/api/v0/models" and server.loads:
            await asyncio.sleep(0.3)  # an answer from before the model was there
        return reply

    async def run():
        provider = make_provider("openai-chat", base_url=URL, api_key=None)
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(slow))
        first = asyncio.create_task(provider.load("m"))
        await asyncio.sleep(0.1)
        first.cancel()
        await provider.load("m")
        return provider.window

    assert (asyncio.run(run()), server.loads) == (32_768, [32_768])


def test_a_busy_lm_studio_is_asked_again():
    server, busy = LmStudio(), [1]

    def answer(request):
        if busy and request.url.path == "/api/v0/models":
            return httpx.Response(503)
        return server(request)

    provider, _ = ask(answer)
    busy.clear()
    asyncio.run(provider.complete(plain("m")))
    assert (provider.window, server.loads) == (32_768, [32_768])
