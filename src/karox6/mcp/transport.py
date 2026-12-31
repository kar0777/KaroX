"""MCP transports: stdio (newline-delimited JSON-RPC) and Streamable HTTP.

The HTTP side is a deliberately small HTTP/1.1 server on asyncio streams (no web
framework): POST carries JSON-RPC and is answered with application/json, GET has no
server-initiated stream (405), DELETE ends an MCP session; a session id from before a
server restart is carried on, as clients may never initialize again. Every request must
carry the access token, either as the last path segment (``/mcp/<token>``, for clients
such as ChatGPT connectors that only take a URL) or as ``Authorization: Bearer``.
Browser origins outside the allow-list are refused (DNS-rebinding protection).
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import re
import secrets
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from karox6.mcp.http_wire import (
    MAX_BODY,
    BadRequest,
    declared_length,
    json_response,
    read_body,
    read_head,
    write_response,
)
from karox6.mcp.oauth import OAuth
from karox6.mcp.protocol import McpServer, parse_error

DRAIN_LIMIT = 64 * 1024  # a refused request's body is read (and dropped) only up to this
MAX_CONNECTIONS = 64
MAX_SESSIONS = 1000  # live sessions, and separately the ids of ended ones
SESSION_ID = re.compile(r"[\x21-\x7e]{1,128}")  # visible ASCII (MCP spec), bounded
TOKEN_FORMAT = re.compile(r"[A-Za-z0-9_-]{16,256}")  # a saved token fits in a URL path
MAX_BATCH = 100
HEAD_TIMEOUT_S = 30.0  # also how long an idle keep-alive connection stays open
BODY_TIMEOUT_S = 60.0
DEFAULT_ORIGINS = ("https://chatgpt.com", "https://chat.openai.com")


# -- Streamable HTTP ------------------------------------------------------------------------


class HttpMcp:
    def __init__(
        self,
        server: McpServer,
        *,
        token: str,
        path: str = "/mcp",
        allowed_origins: Iterable[str] = DEFAULT_ORIGINS,
        oauth: OAuth | None = None,
        access_log: Callable[[str], None] | None = None,
    ) -> None:
        if len(token) < 16:
            raise ValueError("the access token must be at least 16 characters")
        self.server = server
        self.token = token
        self.path = "/" + path.strip("/")
        self.allowed_origins = {o.rstrip("/").lower() for o in allowed_origins}
        self.ended: dict[str, None] = {}  # ids the client ended with DELETE, oldest first
        self._open = 0
        self.oauth = oauth
        self.access_log = access_log
        # A path the HTTPS proxy publishes this server under (Tailscale `--set-path`, set
        # once the tunnel is open). Requests may arrive with or without it.
        self.mount = ""

    async def start(self, host: str, port: int) -> asyncio.Server:
        return await asyncio.start_server(self._connection, host, port, limit=64 * 1024)

    async def _connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._open >= MAX_CONNECTIONS:
            writer.close()
            return
        self._open += 1
        try:
            while True:
                head = await asyncio.wait_for(read_head(reader), HEAD_TIMEOUT_S)
                if head is None:
                    break
                method, target, headers = head
                target = self.unmount(target)
                keep = headers.get("connection", "").lower() != "close"
                # Refuse before reading the body, so an unauthenticated client cannot make
                # the server buffer large uploads: a small body is dropped, a large one
                # ends the connection.
                early = self.precheck(method, target, headers)
                if early is not None and declared_length(headers) > DRAIN_LIMIT:
                    write_response(writer, *early, keep_alive=False)
                    await writer.drain()
                    break
                limit = MAX_BODY if early is None else DRAIN_LIMIT
                body = await asyncio.wait_for(read_body(reader, headers, limit), BODY_TIMEOUT_S)
                status, out, payload = early or await self.respond(method, target, headers, body)
                self._log_request(method, target, status, headers)
                write_response(writer, status, out, payload, keep_alive=keep)
                await writer.drain()
                if not keep:
                    break
        except BadRequest:
            with contextlib.suppress(Exception):
                write_response(
                    writer, *json_response(400, {"error": "bad request"}), keep_alive=False
                )
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, TimeoutError):
            pass
        finally:
            self._open -= 1
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    def precheck(
        self, method: str, target: str, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes] | None:
        """The answer when the body is not needed: health, refused origin, preflight, no token."""
        path = urlsplit(target).path.rstrip("/") or "/"
        if path == "/healthz" and method == "GET":
            return 200, {"Content-Type": "text/plain"}, b"ok\n"
        if self.oauth is not None and self.oauth.handles(path):
            return None  # sign-in endpoints: answered in respond()
        origin = headers.get("origin")
        authorized = self._authorized(path, headers)
        endpoint = path == self.path or path.startswith(self.path + "/")
        preflight = method == "OPTIONS" and endpoint
        # The origin check guards against DNS rebinding: a page in the user's browser
        # reaching this server without knowing the token. A request that carries the token
        # comes from a client the user gave it to, so every connector host (ChatGPT, Claude,
        # Le Chat, a web IDE, ...) works without listing its origin. A preflight carries no
        # credentials and only lets the browser send the real request, which still needs
        # the token.
        # Other paths answer 404 for every origin: connector hosts probe OAuth discovery
        # (/.well-known/...) and read a 404 as "no sign-in needed".
        if origin and endpoint and not (authorized or preflight or self._origin_ok(origin)):
            return json_response(403, {"error": "origin not allowed"})
        cors = self._cors(origin)
        if preflight:
            # Browsers send CORS preflights without credentials: answer before the token check.
            return (
                204,
                {
                    **cors,
                    "Access-Control-Allow-Methods": "POST, GET, DELETE, OPTIONS",
                    "Access-Control-Allow-Headers": "content-type, authorization, "
                    "mcp-session-id, mcp-protocol-version, last-event-id",
                },
                b"",
            )
        if not authorized:
            if path.startswith(self.path) and self.oauth is not None:
                challenge = self.oauth.challenge_header(headers)
                return json_response(401, {"error": "unauthorized"}, {**cors, **challenge})
            return json_response(
                401 if path.startswith(self.path) else 404, {"error": "not found"}, cors
            )
        return None

    async def respond(
        self, method: str, target: str, headers: dict[str, str], body: bytes
    ) -> tuple[int, dict[str, str], bytes]:
        early = self.precheck(method, target, headers)
        if early is not None:
            return early
        path = urlsplit(target).path.rstrip("/") or "/"
        if self.oauth is not None and self.oauth.handles(path):
            # in a thread: a client metadata document may be fetched over the network
            return await asyncio.to_thread(self.oauth.respond, method, target, headers, body)
        cors = self._cors(headers.get("origin"))
        session_id = headers.get("mcp-session-id")
        if method == "DELETE":
            # An id from before a restart is ended just the same: it would be adopted below.
            if session_id and SESSION_ID.fullmatch(session_id) and session_id not in self.ended:
                _remember(self.ended, session_id, None)
                return 200, cors, b""
            return json_response(404, {"error": "unknown session"}, cors)
        if method != "POST":
            return 405, {**cors, "Allow": "POST, DELETE"}, b""
        try:
            message = json.loads(body)
        except (ValueError, RecursionError) as exc:
            return json_response(400, parse_error(str(exc) or type(exc).__name__), cors)
        batch = isinstance(message, list)
        items = message if batch else [message]
        if batch and not 0 < len(items) <= MAX_BATCH:
            return json_response(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32600,
                        "message": f"a batch holds 1 to {MAX_BATCH} messages",
                    },
                },
                cors,
            )
        initializing = any(isinstance(m, dict) and m.get("method") == "initialize" for m in items)
        extra: dict[str, str] = {}
        if initializing:
            session_id = secrets.token_hex(16)
            extra["Mcp-Session-Id"] = session_id
        elif not session_id:
            return json_response(
                400,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "missing Mcp-Session-Id header"},
                },
                cors,
            )
        elif session_id in self.ended or not SESSION_ID.fullmatch(session_id):
            return json_response(
                404,
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32600,
                        "message": "unknown or expired session: initialize again",
                    },
                },
                cors,
            )
        # An id this process never issued is most likely a session with this server before it
        # restarted. The request carries the token, so carry on with it instead of answering
        # 404: some hosted clients never initialize again and the connector would stay broken.
        peer = session_id or ""
        replies = [
            r for r in [await self.server.handle(m, peer=peer) for m in items] if r is not None
        ]
        if not replies:
            return 202, {**cors, **extra}, b""
        payload = replies if batch else replies[0]
        return json_response(200, payload, {**cors, **extra})

    def unmount(self, target: str) -> str:
        if self.mount and (
            target == self.mount or target.startswith((self.mount + "/", self.mount + "?"))
        ):
            return target[len(self.mount) :] or "/"
        return target

    def _authorized(self, path: str, headers: dict[str, str]) -> bool:
        if path.startswith(self.path + "/"):
            return hmac.compare_digest(path[len(self.path) + 1 :].encode(), self.token.encode())
        auth = headers.get("authorization", "")
        if path == self.path and auth.lower().startswith("bearer "):
            given = auth[7:].strip()
            if hmac.compare_digest(given.encode(), self.token.encode()):
                return True
            return self.oauth is not None and self.oauth.valid_access(given)
        return False

    def _log_request(self, method: str, target: str, status: int, headers: dict[str, str]) -> None:
        """One line per request (no query, no token, no body): shows what a client tried."""
        if self.access_log is None:
            return
        path = urlsplit(target).path.replace(self.token, "<token>")
        agent = headers.get("user-agent", "")[:60]
        self.access_log(f"{method} {path[:120]} -> {status}  {agent}")

    def _origin_ok(self, origin: str) -> bool:
        origin = origin.rstrip("/").lower()
        if origin in self.allowed_origins:
            return True
        host = urlsplit(origin).hostname or ""
        return host in ("localhost", "127.0.0.1", "::1")

    def _cors(self, origin: str | None) -> dict[str, str]:
        if not origin:
            return {}
        return {
            "Access-Control-Allow-Origin": origin,
            "Vary": "Origin",
            "Access-Control-Expose-Headers": "Mcp-Session-Id",
        }


def _remember(table: dict[str, Any], key: str, value: Any) -> None:
    table[key] = value
    while len(table) > MAX_SESSIONS:  # forget the oldest
        table.pop(next(iter(table)))


def saved_token(path: Path, *, renew: bool = False) -> str:
    """The HTTP access token kept in ``path`` (made on first use, or anew with ``renew``).

    A token that survives restarts keeps the connector URL pasted into ChatGPT or Claude
    working. The file is readable by its owner only where the OS has such modes (POSIX;
    on Windows the user profile is private already)."""
    if not renew:
        with contextlib.suppress(OSError, UnicodeDecodeError):
            token = path.read_text(encoding="utf-8").strip()
            if TOKEN_FORMAT.fullmatch(token):
                return token
    token = secrets.token_urlsafe(24)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Written beside and renamed over: a crash never leaves a half-written token, and the
    # new file gets 0o600 even when an older one had looser modes.
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    os.replace(tmp, path)
    return token
