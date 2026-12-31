"""Servers over HTTP."""

from __future__ import annotations

import asyncio
import json

import httpx
from tests.mcp_client_kit import write_config
from tests.scripted import ScriptedProvider

from karox6.core.config import SessionConfig
from karox6.mcp.client import close_all, load_mcp_tools
from karox6.mcp.protocol import McpServer
from karox6.mcp.runs import RunManager
from karox6.mcp.transport import HttpMcp

TOKEN = "k" * 24


def test_http_server_with_bearer(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    manager = RunManager(
        lambda ws: SessionConfig(model="t", workspace=ws, home=tmp_path / "home"),
        lambda: ScriptedProvider([]),
        root=root,
    )
    http = HttpMcp(McpServer(manager), token=TOKEN)
    monkeypatch.setenv("TEST_MCP_TOKEN", TOKEN)

    async def go():
        listener = await http.start("127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        config = write_config(
            tmp_path,
            {
                "karox": {
                    "url": f"http://127.0.0.1:{port}/mcp",
                    "bearer_token_env": "TEST_MCP_TOKEN",
                },
                "nokey": {"url": f"http://127.0.0.1:{port}/mcp", "bearer_token_env": "UNSET_X"},
            },
        )
        async with listener:
            tools, handles = await load_mcp_tools(config)
            try:
                by_name = {t.name: t for t in tools}
                assert "mcp__karox__karox_runs" in by_name
                assert all(n.startswith("mcp__karox__") for n in by_name)
                assert by_name["mcp__karox__karox_runs"].read_only is True
                handle = handles[0]
                session_id = handle.connection.session_id
            finally:
                await close_all(handles)
            assert list(http.ended) == [session_id]  # the client ended its MCP session

    asyncio.run(go())


def test_http_event_stream_replies_and_errors(ctx):
    import httpx

    from karox6.mcp.http_connection import HttpConnection
    from karox6.mcp.remote_tool import McpServerHandle, McpTool

    seen = []

    def sse(payload):
        body = "event: message\ndata: " + json.dumps(payload) + "\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

    def handler(request):
        seen.append((request.method, request.headers.get("mcp-session-id")))
        if request.method == "DELETE":
            return httpx.Response(200)
        message = json.loads(request.content)
        rid, method = message.get("id"), message["method"]
        if method == "initialize":
            reply = sse({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "x"}})
            reply.headers["mcp-session-id"] = "sess-1"
            return reply
        if method == "tools/call" and message["params"]["name"] == "fails":
            return sse({"jsonrpc": "2.0", "id": rid, "error": {"code": -1, "message": "nope"}})
        if method == "tools/call":
            result = {"content": [{"type": "text", "text": "bad input"}], "isError": True}
            # a progress notification first, then the reply
            note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
            body = "data: " + json.dumps(note) + "\n\n"
            body += "data: " + json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)
        return httpx.Response(202)

    async def go():
        conn = HttpConnection("http://mcp.test/mcp", transport=httpx.MockTransport(handler))
        await conn.request("initialize", {}, 10)
        assert conn.session_id == "sess-1"
        handle = McpServerHandle("remote", conn, [])
        tool = McpTool(handle, {"name": "check", "inputSchema": {"type": "object"}})
        failing = McpTool(handle, {"name": "fails", "inputSchema": {"type": "object"}})
        result = await tool.run({}, ctx)
        assert result.is_error
        assert result.content == "bad input"
        error = await failing.run({}, ctx)
        assert error.is_error
        assert "nope" in error.content
        await conn.close()

    asyncio.run(go())
    assert seen[0] == ("POST", None)
    assert seen[1] == ("POST", "sess-1")
    assert seen[-1] == ("DELETE", "sess-1")


def test_http_starts_a_new_session_after_404(ctx):
    import httpx

    from karox6.mcp.http_connection import HttpConnection
    from karox6.mcp.remote_tool import McpServerHandle, McpTool

    seen = []
    state = {"session": 0, "expire": False}

    def handler(request):
        sid = request.headers.get("mcp-session-id")
        seen.append((request.method, sid, request.headers.get("mcp-protocol-version")))
        if request.method == "DELETE":
            return httpx.Response(200)
        message = json.loads(request.content)
        if message["method"] == "initialize":
            state["session"] += 1
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": {}}
            headers = {"mcp-session-id": f"s{state['session']}"}
            return httpx.Response(200, json=reply, headers=headers)
        if "id" not in message:
            return httpx.Response(202)
        if state["expire"] or sid != f"s{state['session']}":
            state["expire"] = False
            return httpx.Response(404, text="unknown session")
        text = f"ok {sid}"
        result = {"content": [{"type": "text", "text": text}]}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    async def go():
        conn = HttpConnection("http://mcp.test/mcp", transport=httpx.MockTransport(handler))
        await conn.request("initialize", {"protocolVersion": "x"}, 10)
        tool = McpTool(McpServerHandle("remote", conn, []), {"name": "t"})
        assert (await tool.run({}, ctx)).content == "ok s1"
        state["expire"] = True  # the server restarted and forgot s1
        assert (await tool.run({}, ctx)).content == "ok s2"
        assert state["session"] == 2
        await conn.close()

    asyncio.run(go())
    assert seen[0] == ("POST", None, None)  # the first initialize carries no session headers
    versions = [version for _, _, version in seen]
    assert versions.count(None) == 2  # only the two initialize requests go without it
    assert set(versions) == {None, "2025-06-18"}
    assert [s for m, s, _ in seen if m == "DELETE"] == ["s2"]


def test_http_concurrent_404s_renew_the_session_once(ctx):
    import httpx

    from karox6.mcp.http_connection import HttpConnection
    from karox6.mcp.remote_tool import McpServerHandle, McpTool

    state = {"session": 0, "dead": set()}

    def handler(request):
        sid = request.headers.get("mcp-session-id")
        if request.method == "DELETE":
            return httpx.Response(200)
        message = json.loads(request.content)
        if message["method"] == "initialize":
            assert sid is None  # a new session never reuses the old id
            state["session"] += 1
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": {}}
            return httpx.Response(
                200, json=reply, headers={"mcp-session-id": f"s{state['session']}"}
            )
        if "id" not in message:
            return httpx.Response(202)
        if sid in state["dead"]:
            return httpx.Response(404)
        # a server request that reuses the client's id must not be taken for the reply
        ping = {"jsonrpc": "2.0", "id": message["id"], "method": "ping"}
        reply = {
            "jsonrpc": "2.0",
            "id": message["id"],
            "result": {"content": [{"type": "text", "text": sid}]},
        }
        body = f"data: {json.dumps(ping)}\n\ndata: {json.dumps(reply)}\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)

    async def go():
        conn = HttpConnection("http://mcp.test/mcp", transport=httpx.MockTransport(handler))
        await conn.request("initialize", {"protocolVersion": "x"}, 10)
        tool = McpTool(McpServerHandle("remote", conn, []), {"name": "t"})
        state["dead"].add("s1")
        results = await asyncio.gather(*(tool.run({}, ctx) for _ in range(4)))
        assert [r.content for r in results] == ["s2"] * 4
        assert state["session"] == 2
        await conn.close()

    asyncio.run(go())


def test_sse_message_with_a_line_separator_in_a_string_is_kept():
    from karox6.mcp.http_connection import _events

    payload = {"jsonrpc": "2.0", "id": 1, "result": {"text": "x\N{LINE SEPARATOR}y"}}
    text = "event: message\r\ndata: " + json.dumps(payload, ensure_ascii=False) + "\r\n\r\n"

    async def read():
        return [m async for m in _events(httpx.Response(200, text=text))]

    assert asyncio.run(read()) == [payload]


def test_http_header_carries_the_version_the_server_chose():
    import httpx

    from karox6.mcp.http_connection import HttpConnection

    versions = []

    def handler(request):
        message = json.loads(request.content)
        versions.append(request.headers.get("mcp-protocol-version"))
        if message["method"] == "initialize":
            body = {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {"protocolVersion": "2025-03-26"},
            }
            return httpx.Response(200, json=body)
        if "id" not in message:
            return httpx.Response(202)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": {}})

    async def go():
        conn = HttpConnection("http://mcp.test/mcp", transport=httpx.MockTransport(handler))
        await conn.request("initialize", {"protocolVersion": "2025-06-18"}, 10)
        await conn.notify("notifications/initialized", {})
        await conn.request("tools/list", {}, 10)
        await conn.close()

    asyncio.run(go())
    assert versions == [None, "2025-03-26", "2025-03-26"]
