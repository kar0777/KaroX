"""A direct server and calls to it."""

from __future__ import annotations

from karox6.mcp.direct import DirectTools
from karox6.mcp.protocol import McpServer


def make_server(tmp_path, **kwargs):
    root = tmp_path / "root"
    root.mkdir()
    direct = DirectTools(root, home=tmp_path / "home", **kwargs)
    return McpServer(direct=direct), direct


async def rpc(server, method, params=None):
    message = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        message["params"] = params
    return await server.handle(message)


async def call(server, name, **arguments):
    reply = await rpc(server, "tools/call", {"name": name, "arguments": arguments})
    result = reply["result"]
    return result["content"][0]["text"], result["isError"]
