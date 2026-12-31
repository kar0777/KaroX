"""Servers KaroX starts: their end, their pictures, their faults."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest
from tests.mcp_client_kit import FAKE, write_config

from karox6.mcp import http_connection
from karox6.mcp.client import close_all, load_mcp_tools
from karox6.mcp.remote_tool import render_result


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


def test_stdio_close_leaves_no_process(tmp_path):
    from karox6.mcp.client import connect

    async def go():
        handle = await connect("fake", {"command": sys.executable, "args": [FAKE]})
        proc = handle.connection.proc
        await handle.connection.close()
        assert proc.returncode is not None
        assert proc.stdin.is_closing()

    asyncio.run(go())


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
