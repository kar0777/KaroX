import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest
from tests.scripted import ScriptedProvider, Turn

from karox6.core.config import SessionConfig
from karox6.core.session import Session
from karox6.mcp import client, http_connection, launch
from karox6.mcp.client import close_all, load_mcp_tools
from karox6.mcp.protocol import McpServer
from karox6.mcp.remote_tool import render_result, tool_name
from karox6.mcp.runs import RunManager
from karox6.mcp.transport import HttpMcp
from karox6.tools.base import ToolResult

FAKE = str(Path(__file__).with_name("fake_mcp_server.py"))
TOKEN = "k" * 24


def write_config(tmp_path, servers):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": servers}))
    return path


def test_stdio_server_tools_and_calls(tmp_path, ctx):
    config = write_config(
        tmp_path,
        {
            "fake": {"command": sys.executable, "args": [FAKE]},
            "broken": {"command": str(tmp_path / "no-such-binary")},
            "off": {"command": sys.executable, "args": [FAKE], "disabled": True},
        },
    )

    async def go():
        tools, handles = await load_mcp_tools(config)
        try:
            by_name = {t.name: t for t in tools}
            assert set(by_name) == {"mcp__fake__echo", "mcp__fake__add"}  # paged list, 2 pages
            assert by_name["mcp__fake__add"].read_only is True
            assert by_name["mcp__fake__echo"].read_only is False
            echoed = await by_name["mcp__fake__echo"].run({"text": "hi"}, ctx)
            assert echoed.content == "echo: hi"
            summed = await by_name["mcp__fake__add"].run({"a": 2, "b": 3}, ctx)
            assert json.loads(summed.content) == {"sum": 5}
        finally:
            await close_all(handles)

    asyncio.run(go())


def test_session_uses_mcp_tool(tmp_path):
    config = write_config(tmp_path, {"fake": {"command": sys.executable, "args": [FAKE]}})

    async def go():
        tools, handles = await load_mcp_tools(config)
        provider = ScriptedProvider(
            [Turn(calls=[("mcp__fake__echo", {"text": "from model"})]), Turn(text="ok")]
        )
        cfg = SessionConfig(model="t", workspace=tmp_path, home=tmp_path / "home")
        session = Session(cfg, provider, extra_tools=tools)
        try:
            events = [e async for e in session.run("go")]
        finally:
            await close_all(handles)
        assert events[-1].status == "completed"
        names = [s.name for s in provider.requests[0].tools]
        assert "mcp__fake__echo" in names
        assert "bash" in names or "shell" in names or "powershell" in names
        result = next(m for m in session.messages if m.role == "tool")
        assert result.content == "echo: from model"

    asyncio.run(go())


class Remote:
    """A tool of a server with a definition of ordinary size."""

    read_only = True

    def __init__(self, server, name):
        self.name, self.description = f"mcp__{server}__{name}", f"{name} of {server}. " * 20
        self.parameters = {
            "type": "object",
            "properties": {"id": {"type": "integer"}},
            "required": ["id"],
        }

    async def run(self, args, ctx):
        return ToolResult(f"{self.name} got {args}")


def test_many_mcp_tools_are_shown_by_name_only(tmp_path):
    tools = [
        Remote(s, f"{v}_{n}")
        for s in ("hub", "desk")
        for v in ("get", "list")
        for n in "abcdefghijklmnop"
    ]
    asked = [
        ("mcp_tools", {"query": "mcp__hub__get_a, mcp__desk__list_b"}),
        ("mcp_tools", {"query": "get hub"}),
        ("mcp_call", {"tool": "mcp__hub__get_a", "arguments": {"id": 7}}),
        ("mcp_call", {"tool": "mcp__hub__get_a", "arguments": {}}),
        ("mcp_call", {"tool": "get_a"}),
        ("mcp__desk__list_b", {"id": "3"}),
    ]

    def session(tools, turns):
        cfg = SessionConfig(model="t", workspace=tmp_path, home=tmp_path / "home")
        return Session(cfg, ScriptedProvider(turns), extra_tools=tools)

    async def go():
        chat = session(tools, [Turn(calls=[call]) for call in asked] + [Turn(text="ok")])
        events = [e async for e in chat.run("go")]
        return chat, events

    chat, events = asyncio.run(go())
    sent = {t.name: t for t in chat.provider.requests[0].tools}
    assert "mcp_call" in sent
    assert not any(name.startswith("mcp__") for name in sent)
    assert "mcp__hub__: get_a, get_b" in sent["mcp_call"].description
    first, search, ran, wrong, short, direct = [m for m in chat.messages if m.role == "tool"]
    assert first.content.count("arguments: {") == 2
    assert "40 more match" in search.content
    assert (ran.name, ran.content) == ("mcp_call", "mcp__hub__get_a got {'id': 7}")
    assert "missing required 'id'" in wrong.content
    assert '"properties"' in wrong.content
    assert "Did you mean mcp__hub__get_a or mcp__desk__get_a?" in short.content
    assert direct.content == "mcp__desk__list_b got {'id': 3}"
    # the display and the hooks see the tool itself
    assert [e.name for e in events if e.type == "tool_started"][2] == "mcp__hub__get_a"
    # a few tools stay as they are
    few = session(tools[:3], [])
    assert "mcp__hub__get_a" in {t.name for t in few.tools}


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


def test_helpers():
    assert tool_name("my server", "do.thing") == "mcp__my_server__do_thing"
    assert len(tool_name("s" * 80, "t")) == 64
    assert render_result({"content": [{"type": "image", "data": "x"}]}) == "[image content omitted]"
    assert render_result({"content": []}) == "(no output)"
    text = render_result({"content": [{"type": "resource", "resource": {"text": "body"}}]})
    assert text == "body"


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


def test_stdio_pings_cancels_and_restarts(tmp_path, ctx):
    from karox6.mcp.remote_tool import McpTool

    config = write_config(
        tmp_path, {"fake": {"command": sys.executable, "args": [FAKE], "timeout": 0.5}}
    )

    async def go():
        tools, handles = await load_mcp_tools(config)
        handle = handles[0]
        echo = next(t for t in tools if t.name == "mcp__fake__echo")

        def hidden(name):
            return McpTool(handle, {"name": name, "inputSchema": {"type": "object"}})

        try:
            assert handle.call_timeout == 0.5
            pinged = await hidden("ping_me").run({}, ctx)
            first, second = json.loads(pinged.content)
            assert first == {"jsonrpc": "2.0", "id": "srv-1", "result": {}}
            assert second["id"] == "srv-2"
            assert second["error"]["code"] == -32601

            slow = await hidden("slow").run({"seconds": 1.5}, ctx)
            assert slow.is_error
            assert "did not answer within 0.5s" in slow.content
            handle.call_timeout = 10
            cancelled = await hidden("cancelled").run({}, ctx)
            assert len(json.loads(cancelled.content)) == 1  # the server heard the cancel

            crashed = await hidden("crash").run({}, ctx)
            assert crashed.is_error
            assert "fake crashed on purpose" in crashed.content
            echoed = await echo.run({"text": "back"}, ctx)  # restarted on demand
            assert echoed.content == "echo: back"
            assert handle.restarts == 1
        finally:
            await close_all(handles)

    asyncio.run(go())


def test_failed_server_warning_quotes_its_stderr(tmp_path, capsys):
    code = "import sys; sys.stderr.write('boom: config file missing\\n'); sys.exit(3)"
    config = write_config(tmp_path, {"bad": {"command": sys.executable, "args": ["-c", code]}})
    tools, handles = asyncio.run(load_mcp_tools(config))
    assert tools == []
    assert handles == []
    err = capsys.readouterr().err
    assert "'bad' skipped" in err
    assert "boom: config file missing" in err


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


def test_stdio_close_leaves_no_process(tmp_path):
    from karox6.mcp.client import connect

    async def go():
        handle = await connect("fake", {"command": sys.executable, "args": [FAKE]})
        proc = handle.connection.proc
        await handle.connection.close()
        assert proc.returncode is not None
        assert proc.stdin.is_closing()

    asyncio.run(go())


def test_cancelled_load_closes_the_servers_already_connected(tmp_path, monkeypatch):
    import contextlib

    import pytest

    from karox6.mcp import client

    config = write_config(
        tmp_path,
        {
            "fake": {"command": sys.executable, "args": [FAKE]},
            # Never answers initialize: the load is still waiting on it when cancelled.
            "mute": {"command": sys.executable, "args": ["-c", "import time; time.sleep(60)"]},
        },
    )
    closed: list[str] = []
    real_close = client.close_all

    async def recording_close(handles):
        closed.extend(h.name for h in handles)
        await real_close(handles)

    monkeypatch.setattr(client, "close_all", recording_close)

    async def go():
        task = asyncio.ensure_future(load_mcp_tools(config))
        await asyncio.sleep(3)  # the fake server connects in well under a second
        assert not task.done()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert closed == ["fake"]

    bad = tmp_path / "list.json"
    bad.write_text("[]")
    with pytest.raises(ValueError, match="JSON object"):
        asyncio.run(load_mcp_tools(bad))


def test_stdio_command_is_resolved_through_pathext_on_windows(monkeypatch):
    monkeypatch.setattr(launch.sys, "platform", "win32")
    monkeypatch.setattr(
        launch.shutil, "which", lambda name, path=None: "C:/node/npx.CMD" if name == "npx" else None
    )
    assert launch._executable("npx") == "C:/node/npx.CMD"
    assert launch._executable("no-such-tool") == "no-such-tool"
    monkeypatch.setattr(launch.sys, "platform", "linux")
    assert launch._executable("npx") == "npx"


def test_sse_message_with_a_line_separator_in_a_string_is_kept():
    from karox6.mcp.http_connection import _events

    payload = {"jsonrpc": "2.0", "id": 1, "result": {"text": "x\N{LINE SEPARATOR}y"}}
    text = "event: message\r\ndata: " + json.dumps(payload, ensure_ascii=False) + "\r\n\r\n"

    async def read():
        return [m async for m in _events(httpx.Response(200, text=text))]

    assert asyncio.run(read()) == [payload]


def test_a_resources_only_server_connects_with_no_tools(tmp_path):
    config = write_config(
        tmp_path, {"docs": {"command": sys.executable, "args": [FAKE, "--resources-only"]}}
    )
    warnings = []

    async def go():
        tools, handles = await load_mcp_tools(config, warn=warnings.append)
        try:
            assert tools == []
            assert [h.name for h in handles] == ["docs"]  # connected, not skipped
        finally:
            await close_all(handles)

    asyncio.run(go())
    assert warnings == []


def test_an_image_result_is_saved_to_a_file_not_dropped(tmp_path, ctx):
    from karox6.mcp.remote_tool import McpTool

    config = write_config(tmp_path, {"web": {"command": sys.executable, "args": [FAKE]}})

    async def go():
        _tools, handles = await load_mcp_tools(config)
        try:
            tool = McpTool(handles[0], {"name": "picture"})
            return await tool.run({}, ctx)
        finally:
            await close_all(handles)

    result = asyncio.run(go())
    assert result.content.startswith("shot taken\n[image image/png, ")
    saved = Path(result.content.split("saved to ", 1)[1].rstrip("]"))
    assert saved.read_bytes().startswith(b"\x89PNG")
    assert render_result({"content": [{"type": "image", "data": "x"}]}) == (
        "[image content omitted]"
    )


def test_config_variables_and_the_legacy_sse_type(tmp_path, monkeypatch):
    from karox6.mcp.connection import McpClientError
    from karox6.mcp.launch import expand_vars

    monkeypatch.setenv("KX_TEST_TOKEN", "tok123")
    assert expand_vars("Bearer ${KX_TEST_TOKEN}") == "Bearer tok123"
    assert expand_vars("${env:KX_TEST_TOKEN}/x") == "tok123/x"
    assert expand_vars("$HOME and {plain}") == "$HOME and {plain}"
    monkeypatch.delenv("KX_MISSING_VAR", raising=False)
    with pytest.raises(McpClientError, match="KX_MISSING_VAR"):  # never an empty token
        expand_vars("${KX_MISSING_VAR}")

    config = write_config(
        tmp_path,
        {
            "old": {"type": "sse", "url": "http://127.0.0.1:9/sse"},
            "fake": {
                "command": sys.executable,
                "args": [FAKE],
                "env": {"FAKE_TOKEN": "${KX_TEST_TOKEN}"},
            },
        },
    )
    warnings = []

    async def go():
        tools, handles = await load_mcp_tools(config, warn=warnings.append)
        await close_all(handles)
        return tools

    tools = asyncio.run(go())
    assert {t.name for t in tools} == {"mcp__fake__echo", "mcp__fake__add"}
    assert len(warnings) == 1
    assert "legacy HTTP+SSE" in warnings[0]


def test_same_named_tools_get_a_suffix_instead_of_hiding_one(tmp_path):
    config = write_config(
        tmp_path,
        {
            "a.b": {"command": sys.executable, "args": [FAKE]},
            "a_b": {"command": sys.executable, "args": [FAKE]},
        },
    )
    warnings = []

    async def go():
        tools, handles = await load_mcp_tools(config, warn=warnings.append)
        await close_all(handles)
        return sorted(t.name for t in tools)

    names = asyncio.run(go())
    assert names == ["mcp__a_b__add", "mcp__a_b__add_2", "mcp__a_b__echo", "mcp__a_b__echo_2"]
    assert len(warnings) == 2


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


@pytest.mark.skipif(sys.platform != "win32", reason="npx.cmd process trees are a Windows case")
def test_closing_a_wrapped_server_ends_the_server_under_the_wrapper(tmp_path):
    import subprocess

    from karox6.mcp.client import connect

    pid_file = tmp_path / "child.pid"
    wrapper = (
        "import subprocess, sys; "
        f"p = subprocess.Popen([sys.executable, {FAKE!r}, '--linger']); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); p.wait()"
    )

    def alive(pid):
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], check=False, capture_output=True, text=True
        ).stdout
        return str(pid) in out

    async def go():
        handle = await connect("wrapped", {"command": sys.executable, "args": ["-c", wrapper]})
        await handle.connection.close()

    asyncio.run(go())
    child = int(pid_file.read_text())
    assert not alive(child)


def test_media_from_calls_in_the_same_second_never_overwrite(tmp_path):
    png = "iVBORw0KGgo="
    result = {"content": [{"type": "image", "data": png, "mimeType": "image/png"}]}
    one = render_result(result, save_dir=tmp_path, name="t")
    two = render_result(result, save_dir=tmp_path, name="t")
    assert one != two
    assert len(list(tmp_path.iterdir())) == 2


def test_closing_does_not_wait_for_a_server_that_hangs(monkeypatch):
    import httpx

    async def hangs(request):
        await asyncio.sleep(30)
        return httpx.Response(200)

    async def go():
        conn = http_connection.HttpConnection(
            "http://mcp.test/mcp", transport=httpx.MockTransport(hangs)
        )
        conn.session_id = "s1"
        await asyncio.wait_for(conn.close(), 5)

    monkeypatch.setattr(http_connection, "CLOSE_TIMEOUT_S", 0.05)
    asyncio.run(go())


@pytest.mark.parametrize(
    "spec",
    [
        {"command": "tool", "args": ["-y", "a b", "C:/x"]},
        {"command": "tool", "args": '-y "a b" C:/x'},
        {"command": ["tool", "-y", "a b", "C:/x"]},
    ],
)
def test_the_ways_configs_write_a_command(spec):
    assert launch.expand_words(spec) == ["tool", "-y", "a b", "C:/x"]
    assert client.describe_server(spec) == ("stdio", "tool -y a b C:/x")


def test_a_command_with_an_open_quote_is_reported(tmp_path):
    config = tmp_path / "mcp.json"
    config.write_text('{"mcpServers": {"a": {"command": "tool", "args": "-y \\"b"}}}')
    said = []
    assert asyncio.run(client.load_mcp_tools(config, warn=said.append)) == ([], [])
    assert "skipped: No closing quotation" in said[0]
    assert client.describe_server({"command": "tool", "args": '-y "b'}) == ("stdio", 'tool -y "b')
