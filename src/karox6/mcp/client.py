"""MCP client: external MCP servers become KaroX tools named ``mcp__<server>__<tool>``.

Config (the ``mcpServers`` shape other MCP clients use)::

    {"mcpServers": {
        "files": {"command": "npx", "args": ["-y", "some-server"], "env": {"X": "1"}},
        "remote": {"url": "https://host/mcp", "headers": {"X-Team": "a"},
                   "bearer_token_env": "REMOTE_TOKEN", "timeout": 120}
    }}

stdio servers are spawned as child processes (newline-delimited JSON-RPC); HTTP
servers use Streamable HTTP (JSON or SSE replies, ``Mcp-Session-Id`` kept, a new
session started when the server forgets the old one). Secrets come from the environment
(``bearer_token_env``, or ``${VAR}``, ``${VAR:-default}`` or ``${env:VAR}`` in env, args,
headers and url), never from the config text. ``timeout`` (seconds) limits each
tool call. A server that fails to start is skipped with a warning that quotes the end of
its stderr; the run goes on without it. A stdio server that dies mid-run is restarted
on its next call (at most ``MAX_RESTARTS`` times). Calls that time out or are interrupted
are cancelled on the server (``notifications/cancelled``), and server pings are answered.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from karox6.mcp.connection import call_timeout
from karox6.mcp.http_connection import CONNECT_TIMEOUT_S
from karox6.mcp.launch import expand_words, initialize, open_connection
from karox6.mcp.remote_tool import McpServerHandle, McpTool

MAX_TOOL_PAGES = 1000


async def connect(name: str, spec: dict[str, Any], home: Path | None = None) -> McpServerHandle:
    connection = await open_connection(spec, home)
    try:
        info = await initialize(connection)
        capabilities = info.get("capabilities")
        tools: list[dict[str, Any]] = []
        # A server that declares its capabilities without "tools" (resources or prompts
        # only) is connected with no tools rather than skipped over a failed tools/list.
        if not isinstance(capabilities, dict) or "tools" in capabilities:
            cursor: str | None = None
            seen: set[str] = set()
            for _ in range(MAX_TOOL_PAGES):
                params = {"cursor": cursor} if cursor else {}
                page = await connection.request("tools/list", params, CONNECT_TIMEOUT_S)
                tools += [
                    t for t in page.get("tools") or [] if isinstance(t, dict) and t.get("name")
                ]
                cursor = page.get("nextCursor")
                if not cursor or cursor in seen:  # a server repeating a cursor loops forever
                    break
                seen.add(cursor)
    except BaseException:
        await connection.close()
        raise
    return McpServerHandle(name, connection, tools, spec=spec, call_timeout=call_timeout(spec))


def configured_servers(path: Path) -> dict[str, dict[str, Any]]:
    """The servers a config file names (name -> its spec); empty when there is no file or
    it cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    servers = data.get("mcpServers") or data.get("servers") or {}
    if not isinstance(servers, dict):
        return {}
    return {str(name): spec for name, spec in servers.items() if isinstance(spec, dict)}


def describe_server(spec: dict[str, Any]) -> tuple[str, str]:
    """(transport, where) of a configured server, for display: no environment, no headers
    (they may hold tokens)."""
    if spec.get("url"):
        return "http", str(spec["url"])
    try:
        return "stdio", " ".join(word for word in expand_words(spec) if word)
    except ValueError:  # a quote that is never closed
        return "stdio", f"{spec.get('command')} {spec.get('args')}"


class ServerSkipped(str):
    """The warning for a server that could not be connected: the text as before, plus the
    server's name and the reason for callers that keep track (the chat's /mcp screen)."""

    server: str
    reason: str

    def __new__(cls, server: str, reason: str) -> ServerSkipped:
        self = super().__new__(cls, f"karox: MCP server {server!r} skipped: {reason}\n")
        self.server = server
        self.reason = reason
        return self


async def load_mcp_tools(
    path: Path | None,
    *,
    warn: Callable[[str], object] | None = None,
    extra: dict[str, Any] | None = None,
    home: Path | None = None,
) -> tuple[list[McpTool], list[McpServerHandle]]:
    """Connect every configured server; return their tools and handles (close them later).

    On failure or cancellation part-way, the servers already connected are closed here:
    the caller never received their handles. A server that cannot be connected is reported
    to ``warn`` as a :class:`ServerSkipped` and left out. In ``home`` are the sign-ins.
    """
    report = warn or sys.stderr.write
    servers: dict[str, Any] = {}
    if path is not None:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError(f"{path}: the MCP config must be a JSON object")
        servers = data.get("mcpServers") or data.get("servers") or {}
        if not isinstance(servers, dict):
            raise ValueError(f"{path}: 'mcpServers' must be an object")
    # servers a plugin brings; the user's own config wins on a name both use
    servers = {**(extra or {}), **servers}
    connected: list[McpServerHandle] = []

    async def one(name: str, spec: Any) -> None:
        if not isinstance(spec, dict) or spec.get("disabled"):
            return
        try:
            handle = await asyncio.wait_for(connect(name, spec, home), CONNECT_TIMEOUT_S + 5)
        except Exception as exc:
            reason = str(exc) or f"{type(exc).__name__} (no answer in {CONNECT_TIMEOUT_S:g}s)"
            report(ServerSkipped(name, reason))
            return
        connected.append(handle)

    try:
        names = list(servers)
        await asyncio.gather(*(one(n, servers[n]) for n in names))
        order = {n: i for i, n in enumerate(names)}
        handles = sorted(connected, key=lambda h: order.get(h.name, len(order)))
        tools: list[McpTool] = []
        seen: set[str] = set()
        for handle in handles:
            for spec in handle.tools:
                try:
                    tool = McpTool(handle, spec)
                except Exception as exc:
                    report(
                        f"karox: MCP tool from {handle.name!r} skipped: {type(exc).__name__}: "
                        f"{exc}\n"
                    )
                    continue
                if tool.name in seen:
                    unique = _unique_name(tool.name, seen)
                    report(
                        f"karox: MCP tool {tool.remote_name!r} of {handle.name!r} is named "
                        f"{unique} (its usual name {tool.name} is taken)\n"
                    )
                    tool.name = unique
                seen.add(tool.name)
                tools.append(tool)
    except BaseException:
        await asyncio.shield(close_all(connected))
        raise
    return tools, handles


def _unique_name(name: str, taken: set[str]) -> str:
    for n in itertools.count(2):
        suffix = f"_{n}"
        candidate = name[: 64 - len(suffix)] + suffix
        if candidate not in taken:
            return candidate
    raise AssertionError("unreachable")


async def close_all(handles: list[McpServerHandle]) -> None:
    for handle in handles:
        with contextlib.suppress(Exception):
            await handle.connection.close()
