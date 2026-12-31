"""From a server's configuration to an initialized connection."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

from karox6 import __version__
from karox6.mcp.connection import PROTOCOL_VERSION, Connection, McpClientError, call_timeout
from karox6.mcp.http_connection import CONNECT_TIMEOUT_S, HttpConnection
from karox6.mcp.stdio_connection import StdioConnection

_VAR_RX = re.compile(r"\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _executable(command: str, path: str | None = None) -> str:
    """Windows: ``npx`` is ``npx.cmd``, and CreateProcess never searches PATHEXT, so the
    usual MCP config ``{"command": "npx", ...}`` failed with FileNotFoundError. Resolve
    the name the way a shell would; leave anything unresolvable unchanged."""
    if sys.platform != "win32":
        return command
    return shutil.which(command, path=path) or command


def expand_vars(value: str) -> str:
    """``${VAR}`` and ``${env:VAR}`` (the Claude Code and Cursor spellings) from the
    environment, ``${VAR:-default}`` with a default; an unset variable without one is an
    error, never an empty string sent as a token."""

    def one(match: re.Match[str]) -> str:
        found = os.environ.get(match.group(1))
        if match.group(2) is not None:  # as in a shell: also for an empty variable
            return found or match.group(2)
        if found is None:
            raise McpClientError(f"environment variable {match.group(1)} is not set")
        return found

    return _VAR_RX.sub(one, value)


def expand_words(spec: dict[str, Any]) -> list[str]:
    """The command of a server with its arguments. Some configs write it as one list, or the
    arguments as one line."""
    head, args = spec.get("command") or [], spec.get("args") or []
    if isinstance(args, str):
        split = shlex.shlex(args, posix=True, punctuation_chars=False)
        split.whitespace_split, split.commenters = True, ""
        if os.name == "nt":
            split.escape = ""  # C:\tools is a path
        args = list(split)
    return [str(w) for part in (head, args) for w in (part if isinstance(part, list) else [part])]


def server_url(spec: dict[str, Any]) -> str:
    return expand_vars(str(spec.get("url") or ""))


async def open_connection(
    spec: dict[str, Any], home: Path | None = None
) -> StdioConnection | HttpConnection:
    kind = str(spec.get("type") or spec.get("transport") or "").lower()
    if kind == "sse":
        raise McpClientError(
            "the legacy HTTP+SSE transport is not supported; use the server's Streamable "
            "HTTP endpoint (type 'http', usually the URL ending in /mcp)"
        )
    if spec.get("url"):
        headers = {str(k): expand_vars(str(v)) for k, v in (spec.get("headers") or {}).items()}
        token_env = spec.get("bearer_token_env")
        if token_env:
            token = os.environ.get(str(token_env))
            if not token:
                raise McpClientError(f"environment variable {token_env} is not set")
            headers["Authorization"] = f"Bearer {token}"
        url = server_url(spec)
        auth = None
        if home is not None and not any(name.lower() == "authorization" for name in headers):
            from karox6.mcp.signin import SignedIn

            auth = SignedIn(home, url)
        return HttpConnection(url, headers, call_timeout=call_timeout(spec), auth=auth)
    if words := expand_words(spec):
        env = {str(k): expand_vars(str(v)) for k, v in (spec.get("env") or {}).items()}
        path = env.get("PATH") or env.get("Path")
        command = [_executable(words[0], path), *[expand_vars(word) for word in words[1:]]]
        connection = StdioConnection(command, env, spec.get("cwd"))
        await connection.start()
        return connection
    raise McpClientError("needs 'command' (stdio) or 'url' (HTTP)")


async def initialize(connection: Connection) -> dict[str, Any]:
    result = await connection.request(
        "initialize",
        {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "karox", "version": __version__},
        },
        CONNECT_TIMEOUT_S,
    )
    await connection.notify("notifications/initialized", {})
    return result if isinstance(result, dict) else {}
