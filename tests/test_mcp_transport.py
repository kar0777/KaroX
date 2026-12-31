"""KaroX as an MCP server over stdio and HTTP."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from tests.mcp_kit import TOKEN, make_manager

from karox6 import cli_args, cli_mcp, cli_session
from karox6.mcp.protocol import McpServer
from karox6.mcp.stdio import serve_lines
from karox6.mcp.transport import HttpMcp


def test_stdio_without_stdin_fails_clearly(tmp_path, monkeypatch):
    from karox6.mcp.stdio import serve_stdio

    manager, _ = make_manager(tmp_path, [])
    monkeypatch.setattr("sys.stdin", None)
    with pytest.raises(OSError, match="stdin is not readable"):
        asyncio.run(serve_stdio(McpServer(manager)))


def test_stdio_lines(tmp_path):
    manager, _ = make_manager(tmp_path, [])
    server = McpServer(manager)
    out = []

    async def write(payload):
        out.append(payload)

    async def lines():
        yield json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        yield b"{not json"
        yield json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
        yield json.dumps([{"jsonrpc": "2.0", "id": 2, "method": "ping"}]).encode()

    asyncio.run(serve_lines(server, lines(), write))
    assert {"jsonrpc": "2.0", "id": 1, "result": {}} in out
    assert any(isinstance(o, dict) and o.get("error", {}).get("code") == -32700 for o in out)
    assert [{"jsonrpc": "2.0", "id": 2, "result": {}}] in out
    assert len(out) == 3


def test_http_transport(tmp_path):
    manager, _ = make_manager(tmp_path, [])
    http = HttpMcp(McpServer(manager), token=TOKEN)

    async def go():
        listener = await http.start("127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        init = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        }
        ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
        accept = {"Accept": "application/json, text/event-stream"}
        async with listener, httpx.AsyncClient(base_url=base) as client:
            assert (await client.get("/healthz")).status_code == 200
            assert (await client.post("/mcp", json=init)).status_code == 401
            assert (await client.post("/mcp/wrong-token-xxxxxxxx", json=init)).status_code == 401
            assert (await client.post("/other", json=init)).status_code == 404
            r = await client.post(f"/mcp/{TOKEN}", json=init, headers=accept)
            assert r.status_code == 200
            sid = r.headers["mcp-session-id"]
            assert r.json()["result"]["serverInfo"]["name"] == "karox"
            assert (await client.post(f"/mcp/{TOKEN}", json=ping)).status_code == 400
            # A session id this process never issued (one from before a restart) is
            # carried on; a malformed one is not.
            old = await client.post(f"/mcp/{TOKEN}", json=ping, headers={"Mcp-Session-Id": "x"})
            assert old.status_code == 200
            bad = await client.post(
                f"/mcp/{TOKEN}", json=ping, headers={"Mcp-Session-Id": "x" * 129}
            )
            assert bad.status_code == 404
            ok = await client.post(f"/mcp/{TOKEN}", json=ping, headers={"Mcp-Session-Id": sid})
            assert ok.status_code == 200
            assert ok.json()["result"] == {}
            bearer = {"Mcp-Session-Id": sid, "Authorization": f"Bearer {TOKEN}"}
            assert (await client.post("/mcp", json=ping, headers=bearer)).status_code == 200
            note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            r = await client.post(f"/mcp/{TOKEN}", json=note, headers={"Mcp-Session-Id": sid})
            assert r.status_code == 202
            assert r.content == b""
            assert (await client.get(f"/mcp/{TOKEN}")).status_code == 405
            # A page that does not know the token is refused before the token check; a
            # client that has the token works from any host (Claude, Le Chat, a web IDE).
            evil = {"Mcp-Session-Id": sid, "Origin": "https://evil.example"}
            assert (await client.post("/mcp", json=ping, headers=evil)).status_code == 403
            assert (await client.post("/mcp/wrong-token-xxxxxxxx", headers=evil)).status_code == 403
            other = {"Mcp-Session-Id": sid, "Origin": "https://claude.ai"}
            r = await client.post(f"/mcp/{TOKEN}", json=ping, headers=other)
            assert r.status_code == 200
            assert r.headers["access-control-allow-origin"] == "https://claude.ai"
            r = await client.post("/mcp", json=ping, headers={**other, **bearer})
            assert r.status_code == 200
            preflight = {
                "Origin": "https://claude.ai",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization, content-type",
            }
            r = await client.options("/mcp", headers=preflight)
            assert r.status_code == 204
            assert r.headers["access-control-allow-origin"] == "https://claude.ai"
            for probe in (
                "/.well-known/oauth-protected-resource",
                "/.well-known/oauth-authorization-server",
            ):
                r = await client.get(probe, headers={"Origin": "https://claude.ai"})
                assert r.status_code == 404  # no OAuth: the client goes on without sign-in
            good = {"Mcp-Session-Id": sid, "Origin": "https://chatgpt.com"}
            r = await client.post(f"/mcp/{TOKEN}", json=ping, headers=good)
            assert r.status_code == 200
            assert r.headers["access-control-allow-origin"] == "https://chatgpt.com"
            assert (
                await client.request("DELETE", f"/mcp/{TOKEN}", headers={"Mcp-Session-Id": sid})
            ).status_code == 200
            gone = await client.post(f"/mcp/{TOKEN}", json=ping, headers={"Mcp-Session-Id": sid})
            assert gone.status_code == 404  # ended by the client: not carried on
            garbage = await client.post(
                f"/mcp/{TOKEN}", content=b"{oops", headers={"Mcp-Session-Id": sid}
            )
            assert garbage.status_code == 400

    asyncio.run(go())


def test_short_token_refused(tmp_path):
    manager, _ = make_manager(tmp_path, [])
    with pytest.raises(ValueError, match="at least 16"):
        HttpMcp(McpServer(manager), token="short")


async def exchange(port, data):
    """Send raw bytes, read until the server closes the connection."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(data)
    await writer.drain()
    try:
        return await asyncio.wait_for(reader.read(), 5)
    finally:
        writer.close()


def test_http_hardening(tmp_path):
    manager, _ = make_manager(tmp_path, [])
    http = HttpMcp(McpServer(manager), token=TOKEN)
    init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()

    async def go():
        listener = await http.start("127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        async with listener:
            # A large upload without the token is refused from its headers alone.
            big = b"POST /mcp HTTP/1.1\r\nHost: x\r\nContent-Length: 4194304\r\n\r\n"
            assert (await exchange(port, big)).startswith(b"HTTP/1.1 401")
            for framing in (
                "Content-Length: 5\r\nContent-Length: 0\r\n",
                "Content-Length: 5\r\nTransfer-Encoding: chunked\r\n",
                "Transfer-Encoding: gzip, chunked\r\n",
                "Content-Length: -1\r\n",
                "Content-Length : 5\r\n",
                "X: y\r\n folded\r\n",
            ):
                bad = f"POST /mcp/{TOKEN} HTTP/1.1\r\nHost: x\r\n{framing}\r\nhello".encode()
                assert (await exchange(port, bad)).startswith(b"HTTP/1.1 400"), framing
            # Chunked body with trailer fields, then the next request on the same connection.
            chunked = (
                f"POST /mcp/{TOKEN} HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n"
                f"{len(init):x}\r\n".encode()
                + init
                + b"\r\n0\r\nX-Trailer: 1\r\n\r\n"
                + b"GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"
            )
            out = await exchange(port, chunked)
            assert out.count(b"HTTP/1.1 200") == 2
            assert b'"serverInfo"' in out
            assert out.endswith(b"ok\n")
            # Browsers send CORS preflights without credentials.
            preflight = (
                b"OPTIONS /mcp HTTP/1.1\r\nHost: x\r\nOrigin: https://chatgpt.com\r\n"
                b"Access-Control-Request-Method: POST\r\nConnection: close\r\n\r\n"
            )
            out = await exchange(port, preflight)
            assert out.startswith(b"HTTP/1.1 204")
            assert b"Access-Control-Allow-Origin: https://chatgpt.com" in out

    asyncio.run(go())


def test_http_body_limits_and_session_cap(tmp_path, monkeypatch):
    from karox6.mcp import transport

    manager, _ = make_manager(tmp_path, [])
    http = HttpMcp(McpServer(manager), token=TOKEN)
    target = f"/mcp/{TOKEN}"
    init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()
    monkeypatch.setattr(transport, "MAX_SESSIONS", 2)

    async def go():
        deep = await http.respond("POST", target, {}, b"[" * 100_000 + b"]" * 100_000)
        assert deep[0] == 400
        empty = await http.respond("POST", target, {}, b"[]")
        assert empty[0] == 400
        sids = []
        for _ in range(3):
            status, headers, _ = await http.respond("POST", target, {}, init)
            assert status == 200
            sids.append(headers["Mcp-Session-Id"])
        for sid in sids:
            assert (await http.respond("DELETE", target, {"mcp-session-id": sid}, b""))[0] == 200
        assert list(http.ended) == sids[1:]  # ended ids are remembered up to the cap too

    asyncio.run(go())


def test_http_session_survives_a_restart(tmp_path):
    """A hosted client keeps its Mcp-Session-Id across a server restart and may never
    initialize again: the restarted server carries the session on (token required)."""
    manager, _ = make_manager(tmp_path, [])
    target = f"/mcp/{TOKEN}"
    init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}).encode()
    ping = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode()

    async def go():
        before = HttpMcp(McpServer(manager), token=TOKEN)
        sid = (await before.respond("POST", target, {}, init))[1]["Mcp-Session-Id"]
        after = HttpMcp(McpServer(manager), token=TOKEN)  # a new process: no sessions
        status, _, body = await after.respond("POST", target, {"mcp-session-id": sid}, ping)
        assert status == 200
        assert json.loads(body)["result"] == {}
        wrong = "/mcp/wrong-token-xxxxxxxx"
        assert (await after.respond("POST", wrong, {"mcp-session-id": "s2"}, ping))[0] == 401
        # A session the client ended stays ended, also one from before the restart.
        for ended in (sid, "from-the-old-process"):
            headers = {"mcp-session-id": ended}
            assert (await after.respond("DELETE", target, headers, b""))[0] == 200
            assert (await after.respond("POST", target, headers, ping))[0] == 404
            assert (await after.respond("DELETE", target, headers, b""))[0] == 404
        bad = {"mcp-session-id": "has space"}
        assert (await after.respond("POST", target, bad, ping))[0] == 404

    asyncio.run(go())


def test_http_token_is_kept_across_restarts(tmp_path, monkeypatch):
    import os
    import stat

    monkeypatch.delenv("KAROX_MCP_TOKEN", raising=False)
    args = cli_args.build_parser().parse_args(["mcp", "--model", "m", "--http", "0"])
    renew = cli_args.build_parser().parse_args(
        ["mcp", "--model", "m", "--http", "0", "--new-token"]
    )
    token, kept = cli_mcp._http_token(args, tmp_path)
    assert kept == tmp_path / "mcp" / "http-token"
    assert cli_mcp._http_token(args, tmp_path) == (token, kept)  # the next start: same URL
    if os.name == "posix":
        assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    renewed, _ = cli_mcp._http_token(renew, tmp_path)
    assert renewed != token
    assert cli_mcp._http_token(args, tmp_path)[0] == renewed
    kept.write_text("short\n")  # a damaged file gets a new token
    fresh, _ = cli_mcp._http_token(args, tmp_path)
    assert len(fresh) >= 16
    assert fresh not in (token, renewed)
    assert sorted(p.name for p in kept.parent.iterdir()) == ["http-token"]
    # A token from the environment wins, leaves it, and is never saved.
    monkeypatch.setenv("KAROX_MCP_TOKEN", "e" * 32)
    assert cli_mcp._http_token(renew, tmp_path) == ("e" * 32, None)
    assert "KAROX_MCP_TOKEN" not in os.environ
    assert kept.read_text().strip() == fresh


def test_cli_drops_api_key_from_environment(monkeypatch):
    import os

    monkeypatch.setenv("TEST_LLM_KEY", "test-secret-value")
    args = cli_args.build_parser().parse_args(
        ["run", "--model", "m", "--api-key-env", "TEST_LLM_KEY", "--base-url", "http://x/v1", "t"]
    )
    provider = cli_session.provider(args)
    assert "TEST_LLM_KEY" not in os.environ  # agent shell commands inherit os.environ
    asyncio.run(provider.aclose())
