"""Model servers on this computer that are busy, shut, interrupted or only pass things on."""

import asyncio
import json
import time
from dataclasses import replace

import httpx
import pytest
from tests.local_kit import URL, Ollama, ask, plain, plain_server

from karox6.core.messages import Message, ToolCall
from karox6.effort import parse_effort
from karox6.providers import make_provider
from karox6.providers.base import ProviderError
from karox6.providers.local import LocalProvider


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


def test_words_of_karox_after_a_result_do_not_begin_a_new_turn():
    """Qwen's template drops all reasoning before the last user message, so the server would
    read the whole conversation again for them."""
    call = ToolCall("c1", "read", '{"file_path": "a"}')
    said = [
        Message("user", "Fix a."),
        Message("assistant", "", tool_calls=[call], reasoning="Look first."),
        Message("tool", "1 line", tool_call_id="c1", name="read"),
    ]
    note = Message("user", "Write a checkpoint.", meta={"kind": "compaction_request"})
    server = Ollama()
    ask(server, messages=[*said, note])
    ask(server, messages=[*said, Message("user", "And b.")])
    noted, asked = (chat["messages"] for chat in server.chats)
    assert [m["role"] for m in noted] == ["system", "user", "assistant", "tool"]
    assert noted[-1]["content"] == "1 line\n\nWrite a checkpoint."
    assert asked[-1] == {"role": "user", "content": "And b."}
    assert said[-1].content == "1 line"
