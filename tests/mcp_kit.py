"""A run manager and calls to its MCP server."""

from __future__ import annotations

import base64
import hashlib

from tests.scripted import ScriptedProvider

from karox6.core.config import SessionConfig
from karox6.mcp.runs import RunManager

TOKEN = "t" * 24
REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"


def make_manager(tmp_path, turns, **kwargs):
    providers = []

    def config(ws):
        return SessionConfig(model="test", workspace=ws, home=tmp_path / "home")

    def provider():
        p = ScriptedProvider(list(turns))
        providers.append(p)
        return p

    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    manager = RunManager(config, provider, root=root, **kwargs)
    return manager, providers


def call(server, method, params=None, rid=1):
    message = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        message["params"] = params
    return server.handle(message)


def tool(server, name, **arguments):
    async def go():
        reply = await call(server, "tools/call", {"name": name, "arguments": arguments})
        return reply["result"]

    return go()


async def finish(manager, run_id):
    since = 0
    for _ in range(50):
        view = await manager.status(run_id, since=since, wait_s=1)
        since = view["next"]
        if view["status"] != "running":
            return view
    raise AssertionError("run did not finish")


def pkce():
    verifier = "v" * 64
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
