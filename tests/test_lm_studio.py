"""A model in LM Studio that nobody has loaded yet."""

import asyncio
import json

import httpx
import pytest

from local_kit import ask, plain, plain_server

FULL = {"error": {"type": "model_load_failed", "message": "insufficient system resources"}}
ODD_KEY = {"error": {"code": "unrecognized_keys"}}


class LmStudio:
    """As LM Studio 0.4 answers; ``fits``: the largest window its memory holds."""

    def __init__(self, fits=1_000_000, *, loaded=None, most=262_144, old=False):
        self.entry = {"id": "m", "state": "not-loaded", "max_context_length": most}
        if loaded:
            self.entry["loaded_context_length"] = loaded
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
        self.entry["loaded_context_length"] = body["context_length"]
        return httpx.Response(200, json={"instance_id": "m", "status": "loaded"})


@pytest.mark.parametrize(
    ("server", "wanted", "loads"),
    [
        (LmStudio(), None, [32_768]),
        (LmStudio(old=True), None, [32_768]),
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
    del server.entry["loaded_context_length"]
    asyncio.run(provider.complete(plain("m")))
    assert server.loads == [32_768, 32_768]


def test_no_room_at_all_leaves_it_to_the_first_request():
    provider, reply = ask(LmStudio(fits=0))
    assert (provider.window, reply.message.content) == (None, "Hi")
