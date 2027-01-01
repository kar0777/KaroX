"""Model servers on this computer: KaroX asks them how large a window they give."""

import asyncio
import json
import time
from dataclasses import replace

import httpx
import pytest

from karox6.addresses import is_local
from karox6.core.config import SessionConfig
from karox6.core.messages import Message, ToolCall
from karox6.effort import parse_effort
from karox6.providers import make_provider
from karox6.providers.base import ModelRequest, ProviderError, ToolSpec
from karox6.providers.local import LocalProvider
from karox6.tools.fs import ReadTool

URL = "http://127.0.0.1:11434/v1"
CARD = 8_000_000_000


class Ollama:
    """/api of an Ollama whose model takes ``fits`` tokens on the graphics card."""

    def __init__(self, fits=200_000, memory=1_000_000, most=262_144, parameters="", running=0):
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
        on_card = CARD if self.window <= self.fits else CARD // 2
        size = {"size": CARD, "size_vram": on_card}
        return [{"name": "m:latest", "context_length": self.window, **size}]


def ask(server, wanted=None, **request):
    provider = make_provider("openai-chat", base_url=URL, api_key=None, window=wanted)
    assert isinstance(provider, LocalProvider)
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    request.setdefault("messages", [Message("user", "hi")])
    reply = asyncio.run(provider.complete(ModelRequest(model="m", system="s", **request)))
    return provider, reply


def test_ollama_gets_a_window_an_agent_can_work_in():
    server = Ollama()
    provider, reply = ask(server)
    assert reply.message.content == "Hello"
    assert (provider.window, server.loads) == (32_768, [32_768])
    sent = server.chats[0]
    assert sent["options"]["num_ctx"] == 32_768
    assert (sent["truncate"], sent["shift"]) == (False, False)


@pytest.mark.parametrize(
    ("server", "wanted", "window"),
    [
        (Ollama(fits=20_000), None, 16_384),  # the larger one would leave the card
        (Ollama(memory=10_000), None, 8_192),  # not enough memory
        (Ollama(most=8_192), None, 8_192),  # the model itself takes no more
        (Ollama(running=131_072), None, 131_072),  # the user's own, larger setting
        (Ollama(parameters="temperature 1\nnum_ctx   65536"), None, 65_536),
        (Ollama(running=4_096), None, 32_768),  # Ollama's default is no setting of the user
        (Ollama(fits=20_000), 48_000, 48_000),  # --context-window decides
    ],
)
def test_the_window_fits_the_card_the_memory_and_the_user(server, wanted, window):
    provider, _ = ask(server, wanted)
    assert provider.window == window
    assert server.chats[0]["options"]["num_ctx"] == window


def test_a_model_too_large_for_the_memory_is_an_error_that_says_so():
    with pytest.raises(ProviderError, match="more system memory"):
        ask(Ollama(memory=1_000))


def test_a_conversation_with_calls_goes_to_ollama_and_back():
    server = Ollama()
    call = {"id": "c9", "function": {"index": 0, "name": "read", "arguments": {"file_path": "b"}}}
    server.reply = [
        {"message": {"thinking": "Now b."}},
        {"message": {"tool_calls": [call]}},
        {"message": {"tool_calls": [{**call, "id": "c10"}]}},
        {
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 300,
            "prompt_eval_cached_count": 200,
            "eval_count": 9,
        },
    ]
    history = [
        Message("user", "read a"),
        Message(
            "assistant",
            "",
            tool_calls=[ToolCall("c1", "read", '{"file_path": "a"}')],
            reasoning="First a.",
        ),
        Message("tool", "1: x", tool_call_id="c1", name="read"),
    ]
    tools = [ToolSpec("read", "Read a file", {"type": "object"})]
    _, reply = ask(
        server, messages=history, tools=tools, max_output_tokens=500, reasoning_effort="none"
    )
    sent = server.chats[0]
    assert sent["messages"][2] == {
        "role": "assistant",
        "content": "",
        "thinking": "First a.",
        "tool_calls": [{"id": "c1", "function": {"name": "read", "arguments": {"file_path": "a"}}}],
    }
    assert sent["messages"][3]["tool_name"] == "read"
    assert (sent["think"], sent["options"]["num_predict"]) == (False, 500)
    assert sent["tools"][0]["function"]["name"] == "read"
    assert [c.id for c in reply.message.tool_calls] == ["c9", "c10"]
    assert json.loads(reply.message.tool_calls[0].arguments) == {"file_path": "b"}
    assert reply.message.reasoning == "Now b."
    assert reply.finish_reason == "tool_calls"
    assert (reply.usage.input_tokens, reply.usage.cached_tokens) == (300, 200)


def test_a_reply_cut_by_the_window_and_one_that_breaks_off():
    server = Ollama()
    server.reply = [{"message": {"content": "Hel"}}, {"done": True, "done_reason": "length"}]
    assert ask(server)[1].finish_reason == "length"
    server = Ollama()
    server.reply = [{"message": {"content": "Hel"}}]
    with pytest.raises(ProviderError, match="stream ended"):
        ask(server)
    server = Ollama()
    server.reply = [{"error": "llama runner process has terminated"}]
    with pytest.raises(ProviderError, match="runner process"):
        ask(server)


def plain_server(pages):
    def answer(request):
        if request.url.path == "/v1/chat/completions":
            done = {"message": {"role": "assistant", "content": "Hi"}, "finish_reason": "stop"}
            return httpx.Response(200, json={"choices": [done]})
        page = pages.get(request.url.path)
        return httpx.Response(200 if page else 404, json=page or {})

    return answer


@pytest.mark.parametrize(
    ("pages", "window"),
    [
        ({"/api/v0/models": {"data": [{"id": "m", "loaded_context_length": 4096}]}}, 4096),
        ({"/props": {"default_generation_settings": {"n_ctx": 16384}}}, 16384),
        ({"/v1/models": {"data": [{"id": "m", "max_model_len": 65536}]}}, 65536),
        ({"/v1/models": {"data": [{"id": "m"}]}}, None),
        ({}, None),
    ],
)
def test_other_servers_say_their_window(pages, window):
    provider, reply = ask(plain_server(pages))
    assert reply.message.content == "Hi"
    assert provider.window == window
    assert bool(provider.tip) == (window == 4096)


def test_which_servers_are_local():
    named = ("http://gpu-box:11434/v1", "http://nas.local/v1")
    for url in (URL, "http://localhost:1234/v1", "http://192.168.1.5:8000/v1", *named):
        assert is_local(url)
    for url in (None, "", "https://api.openai.com/v1", "https://8.8.8.8/v1", "http://x:port"):
        assert not is_local(url)
    # An Ollama somewhere else: its window matters, but nothing goes to it unasked.
    away = "http://gpu.example.org:11434/v1"
    assert isinstance(make_provider("openai-chat", base_url=away, api_key=None), LocalProvider)
    assert not is_local(away)


def test_a_small_window_is_used_and_not_thrown_away():
    assert SessionConfig("m").compaction_threshold(32_768) == 20_480  # was 8,000
    assert SessionConfig("m").compaction_threshold(16_384) == 10_240
    assert SessionConfig("m").compaction_threshold(200_000) == 152_000  # as before
    long_replies = SessionConfig("m", max_output_tokens=32_000)
    assert long_replies.compaction_threshold(64_000) + 32_000 < 64_000


def test_read_gives_a_small_window_less_at_once(ctx):
    (ctx.workspace / "big.txt").write_text("some words\n" * 5000)
    ctx.result_chars = 10_000
    result = asyncio.run(ReadTool().run({"file_path": "big.txt"}, ctx))
    assert 9_000 < len(result.content) < 10_400
    assert "to continue" in result.content


def plain(model):
    return ModelRequest(model=model, system="", messages=[Message("user", "hi")])


def test_a_model_that_fails_leaves_the_one_before_it_working():
    server = Ollama()
    provider, _ = ask(server)

    def broken(request):
        if b'"nope"' in request.content:
            return httpx.Response(404, json={"error": "model 'nope' not found"})
        return server(request)

    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(broken))

    async def both():
        with pytest.raises(ProviderError, match="not found"):
            await provider.complete(plain("nope"))
        await provider.complete(plain("m"))

    asyncio.run(both())
    assert len(server.chats) == 2  # in its own protocol again


def test_a_server_too_busy_to_say_what_it_is_is_asked_again():
    server, busy = Ollama(), [True]

    def answer(request):
        if busy and request.url.path == "/api/version":
            busy.pop()
            raise httpx.ReadTimeout("busy")
        if request.url.path.startswith("/api") and request.url.path != "/api/v0/models":
            return server(request)
        return plain_server({})(request)

    provider, _ = ask(answer)
    assert (provider.window, server.chats) == (None, [])
    asyncio.run(provider.complete(plain("m")))
    assert (provider.window, len(server.chats)) == (32_768, 1)


def test_the_key_goes_with_every_request_and_own_fields_get_through():
    server, keys = Ollama(), set()

    def gateway(request):
        keys.add(request.headers.get("Authorization"))
        return server(request)

    provider = make_provider("openai-chat", base_url=URL, api_key="k")
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(gateway))
    extra = {"think": False, "options": {"top_k": 5}, "store": True}
    request = replace(plain("m"), extra_body=extra)
    asyncio.run(provider.complete(request))
    assert keys == {"Bearer k"}
    sent = server.chats[0]
    assert (sent["think"], sent["options"]["top_k"], "store" in sent) == (False, 5, False)


def test_a_finished_reply_survives_a_broken_connection():
    server = Ollama()

    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            for line in server.reply:
                yield json.dumps(line).encode() + b"\n"
            raise httpx.ReadError("reset")

    def answer(request):
        if request.url.path == "/api/chat":
            return httpx.Response(200, stream=Broken())
        return server(request)

    assert ask(answer)[1].message.content == "Hello"


def test_effort_none_turns_the_thinking_off():
    assert parse_effort("none", "openai-chat", "qwen3.5:4b", None, URL) == "none"
    assert parse_effort("none", "openai-chat", "some-model", None, "https://x.example/v1") is None


@pytest.mark.parametrize("status", [401, 503])
def test_a_server_that_did_not_let_us_in_is_asked_again(status):
    server, shut = Ollama(), [True]

    def gateway(request):
        if shut and request.url.path != "/v1/chat/completions":
            return httpx.Response(status, text="no")
        if request.url.path == "/v1/chat/completions":
            return plain_server({})(request)
        return server(request)

    provider, _ = ask(gateway)
    assert provider.window is None
    shut.clear()  # the key was typed, the gateway is back
    asyncio.run(provider.complete(plain("m")))
    assert (provider.window, len(server.chats)) == (32_768, 1)


def test_lm_studio_loads_a_model_with_the_first_request():
    entry = {"id": "m", "state": "not-loaded"}
    provider, _ = ask(plain_server({"/api/v0/models": {"data": [entry]}}))
    assert provider.window is None
    entry["loaded_context_length"] = 4096
    asyncio.run(provider.complete(plain("m")))
    assert provider.window == 4096


def test_a_model_taken_away_in_the_middle_is_not_an_end():
    server = Ollama()
    server.reply[-1] = {"done": True, "done_reason": "unload"}
    with pytest.raises(ProviderError):
        ask(server)


def test_an_unknown_limit_does_not_cut_what_the_user_asked_for():
    assert ask(Ollama(most=0), 65_536)[0].window == 65_536
    assert ask(Ollama(most=0))[0].window == 32_768


def test_an_odd_page_is_an_error_to_try_again():
    server = Ollama()

    def odd(request):
        if request.url.path == "/api/show":
            return httpx.Response(200, text="<html>")
        return server(request)

    with pytest.raises(ProviderError, match="invalid JSON"):
        ask(odd)

    def no_list(request):
        return httpx.Response(502) if request.url.path == "/api/ps" else server(request)

    assert ask(no_list)[0].window == 32_768


def test_an_interrupted_load_leaves_the_right_connection(monkeypatch):
    """The thread that opens the connection goes on after load() was cancelled."""
    server, keys = Ollama(), []

    def answer(request):
        keys.append(request.headers.get("Authorization"))
        return server(request)

    def slow(self):
        time.sleep(0.1)
        return httpx.AsyncClient(transport=httpx.MockTransport(answer))

    monkeypatch.setattr(LocalProvider, "_open", slow)
    provider = make_provider("openai-chat", base_url=URL, api_key="k")

    async def twice():
        first = asyncio.create_task(provider.load("m"))
        await asyncio.sleep(0.05)
        first.cancel()
        await provider.complete(plain("m"))
        await asyncio.sleep(0.1)
        await provider.complete(plain("m"))

    asyncio.run(twice())
    assert set(keys) == {"Bearer k"}


def test_the_port_says_ollama_and_every_kind_goes_past_a_proxy():
    far = make_provider("openai-chat", base_url="https://api.example.com/v1/:11434", api_key=None)
    assert not isinstance(far, LocalProvider)
    near = make_provider("anthropic", base_url="http://127.0.0.1:11434", api_key="k")
    assert near._http().trust_env is False


def test_a_model_in_the_cloud_of_ollama_is_not_loaded():
    server = Ollama(most=131_072)
    provider = make_provider("openai-chat", base_url=URL, api_key=None)
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    asyncio.run(provider.complete(plain("kimi-k2.6:cloud")))
    assert (provider.window, server.loads, provider.away) == (131_072, [], True)
    assert not ask(Ollama())[0].away
