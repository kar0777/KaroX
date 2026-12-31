"""The HTTP side of the MCP client against servers that are not quite like the examples."""

import asyncio
import json

import httpx
import pytest

from karox6.mcp.connection import McpClientError
from karox6.mcp.http_connection import HttpConnection
from karox6.mcp.launch import expand_vars


def reply(rid, **result):
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def ask(handler, url="http://tools.test/mcp", timeout=5.0, headers=None):
    """One request to a server played by ``handler(request) -> response``."""
    seen = []

    async def serve(request):
        seen.append(request)
        answer = handler(request)
        return await answer if asyncio.iscoroutine(answer) else answer

    async def go():
        connection = HttpConnection(url, headers, transport=httpx.MockTransport(serve))
        try:
            return await connection.request("tools/list", {}, timeout)
        finally:
            await connection.close()

    return asyncio.run(go()), seen


class Stream(httpx.AsyncByteStream):
    """Events that arrive one by one on a connection that never closes."""

    def __init__(self, *messages, gate=None):
        self.messages, self.gate = messages, gate

    async def __aiter__(self):
        for number, message in enumerate(self.messages):
            if number and self.gate is not None:
                await self.gate.wait()
            yield f"event: message\ndata: {json.dumps(message)}\n\n".encode()
        await asyncio.sleep(3600)


SSE = {"content-type": "text/event-stream"}


def test_a_stream_that_stays_open_does_not_hold_the_reply():
    result, _ = ask(lambda r: httpx.Response(200, headers=SSE, stream=Stream(reply(1, tools=[]))))
    assert result == {"tools": []}


def test_a_server_that_asks_first_gets_its_answer():
    answered = asyncio.Event()

    def server(request):
        body = json.loads(request.content)
        if "method" not in body:
            assert body == {"jsonrpc": "2.0", "id": "p1", "result": {}}
            answered.set()
            return httpx.Response(202)
        ping = {"jsonrpc": "2.0", "id": "p1", "method": "ping"}
        stream = Stream(ping, reply(1, tools=["a"]), gate=answered)
        return httpx.Response(200, headers=SSE, stream=stream)

    assert ask(server)[0] == {"tools": ["a"]}


def test_a_redirect_on_the_same_server_is_followed():
    def server(request):
        if request.url.path == "/mcp":
            return httpx.Response(307, headers={"location": "/mcp/"})
        assert request.method == "POST"
        return httpx.Response(200, json=reply(json.loads(request.content)["id"], tools=[]))

    result, seen = ask(server)
    assert result == {"tools": []}
    assert [r.url.path for r in seen] == ["/mcp", "/mcp/"]


@pytest.mark.parametrize("target", ["https://other.test/mcp", "http://tools.test:99/mcp"])
def test_a_token_does_not_follow_a_redirect_elsewhere(target):
    seen = []

    def server(request):
        seen.append(request.url.host)
        return httpx.Response(307, headers={"location": target})

    with pytest.raises(McpClientError, match="HTTP 307"):
        ask(server, headers={"Authorization": "Bearer secret"})
    assert seen == ["tools.test"]


def test_a_circle_of_redirects_ends():
    with pytest.raises(McpClientError, match="circle"):
        ask(lambda r: httpx.Response(307, headers={"location": "/mcp"}))


def test_a_page_instead_of_a_reply_is_quoted():
    with pytest.raises(McpClientError, match="Welcome"):
        ask(lambda r: httpx.Response(200, text="<html>Welcome</html>"))
    with pytest.raises(McpClientError, match="bearer_token_env"):
        ask(lambda r: httpx.Response(401, text="no"))


def test_a_batch_and_an_id_sent_as_text_are_understood():
    batch = [{"jsonrpc": "2.0", "method": "notifications/message"}, reply("1", tools=["x"])]
    assert ask(lambda r: httpx.Response(200, json=batch))[0] == {"tools": ["x"]}


def test_a_server_that_never_answers_is_given_up_and_told():
    def server(request):
        return httpx.Response(200, headers=SSE, stream=Stream({"method": "notifications/x"}))

    with pytest.raises(TimeoutError):
        ask(server, timeout=0.2)


def test_a_variable_may_have_a_default(monkeypatch):
    monkeypatch.setenv("SET", "yes")
    monkeypatch.setenv("EMPTY", "")
    monkeypatch.delenv("UNSET", raising=False)
    assert (
        expand_vars("${SET:-a}/${EMPTY:-b}/${UNSET:-http://c:1}/${UNSET:-}") == "yes/b/http://c:1/"
    )
    with pytest.raises(McpClientError):
        expand_vars("${UNSET}")
