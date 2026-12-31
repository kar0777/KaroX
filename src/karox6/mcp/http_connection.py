"""A server at an address, spoken to over HTTP."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
from collections.abc import AsyncIterator, Coroutine
from typing import Any

import httpx

from karox6.mcp.connection import (
    CALL_TIMEOUT_S,
    PROTOCOL_VERSION,
    McpClientError,
    answer_to,
    negotiated_version,
    result_of,
)
from karox6.providers.base import sse_lines

CLOSE_TIMEOUT_S = 5.0  # telling a server that the session is over
MAX_REDIRECTS = 4
CONNECT_TIMEOUT_S = 30.0


class _SessionExpired(Exception):
    def __init__(self, session: str | None) -> None:
        super().__init__(session)
        self.session = session


class HttpConnection:
    def __init__(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        *,
        call_timeout: float = CALL_TIMEOUT_S,
        transport: httpx.AsyncBaseTransport | None = None,
        auth: httpx.Auth | None = None,
    ) -> None:
        self.url = url
        self.headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            **(headers or {}),
        }
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(max(call_timeout, CONNECT_TIMEOUT_S) + 5, connect=20.0),
            transport=transport,
            auth=auth,
        )
        self.session_id: str | None = None
        self._initialized = False
        self._init_params: dict[str, Any] | None = None
        self.protocol_version = PROTOCOL_VERSION  # what the server's initialize chose
        self._ids = itertools.count(1)
        self._background: set[asyncio.Task[Any]] = set()
        self._session_lock = asyncio.Lock()

    def _headers(self, *, fresh: bool = False) -> dict[str, str]:
        headers = dict(self.headers)
        if not fresh:  # an initialize request carries neither header
            if self._initialized:
                headers["MCP-Protocol-Version"] = self.protocol_version
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
        return headers

    async def request(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        if method == "initialize":
            self._init_params = params
        try:
            return await self._request(method, params, timeout)
        except _SessionExpired as expired:
            # The server forgot the session (restart, idle expiry): the spec says start a
            # new one with a fresh initialize, then repeat the request once.
            await self._renew(expired.session, timeout)
            try:
                return await self._request(method, params, timeout)
            except _SessionExpired:
                raise McpClientError("HTTP 404: the server dropped the new session too") from None

    async def _renew(self, stale: str | None, timeout: float) -> None:
        if self._init_params is None:
            raise McpClientError("HTTP 404 before the session was initialized")
        async with asyncio.timeout(timeout), self._session_lock:  # waiting counts too
            if self.session_id != stale:
                return  # a concurrent call already started the new session
            await self._request("initialize", self._init_params, min(timeout, CONNECT_TIMEOUT_S))
            await self.notify("notifications/initialized", {})

    async def _request(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        rid = next(self._ids)
        payload = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        fresh = method == "initialize"
        sent_session = None if fresh else self.session_id
        try:
            async with asyncio.timeout(timeout):
                response, reply = await self._exchange(payload, fresh=fresh)
        except (TimeoutError, asyncio.CancelledError) as exc:
            if method != "initialize":
                reason = "interrupted" if isinstance(exc, asyncio.CancelledError) else "timed out"
                self._cancel(rid, reason)
            raise
        if response.status_code == 404 and sent_session:
            raise _SessionExpired(sent_session)
        if response.status_code >= 300:
            text = f"HTTP {response.status_code}: {response.text[:300]}"
            if response.status_code == 401:
                text = (
                    "HTTP 401, the server wants a sign-in: /mcp login SERVER in the chat, or a "
                    f"token in the environment variable bearer_token_env names. {text}"
                )
            raise McpClientError(text)
        result = result_of(reply)
        if method == "initialize":
            self.session_id = response.headers.get("mcp-session-id") or None
            self.protocol_version = negotiated_version(result)
            self._initialized = True
        return result

    async def _exchange(
        self, payload: dict[str, Any], *, fresh: bool
    ) -> tuple[httpx.Response, Any]:
        """POST a request; its reply, taken as soon as it is there: a server may keep the
        event stream open behind it, and may ask something itself before it answers."""
        for _ in range(MAX_REDIRECTS):
            headers = self._headers(fresh=fresh)
            async with self.client.stream(
                "POST", self.url, json=payload, headers=headers
            ) as response:
                if response.status_code in (307, 308):
                    moved = response.url.join(response.headers.get("location", ""))
                    if _same_site(response.url, moved):  # tokens go to no other server
                        self.url = str(moved)
                        continue
                kind = response.headers.get("content-type", "")
                if response.status_code >= 300 or "text/event-stream" not in kind:
                    await response.aread()
                    if response.status_code >= 300:
                        return response, None
                    try:
                        found = _reply_in(response.json(), payload["id"])
                    except ValueError:
                        found = None
                    if found is None:
                        said = response.text[:200] or "nothing"
                        raise McpClientError(f"no JSON-RPC reply, the server sent: {said}")
                    return response, found
                async for message in _events(response):
                    if isinstance(message, dict) and "method" in message:
                        if "id" in message:
                            self._later(self._answer(message))
                        continue
                    found = _reply_in(message, payload["id"])
                    if found is not None:
                        return response, found
                raise McpClientError("no reply in the event stream")
        raise McpClientError("the server redirects in a circle")

    async def _answer(self, message: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(10):
                await self.client.post(self.url, json=answer_to(message), headers=self._headers())

    def _later(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(work)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _cancel(self, rid: int, reason: str) -> None:
        params = {"requestId": rid, "reason": reason}
        self._later(self._quiet_notify("notifications/cancelled", params))

    async def _quiet_notify(self, method: str, params: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.notify(method, params), 10)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        await self.client.post(self.url, json=payload, headers=self._headers())

    async def close(self) -> None:
        if self._background:  # pending cancel notices; asyncio.wait never raises for them
            _, pending = await asyncio.wait(set(self._background), timeout=2)
            for task in pending:  # a stalled notice must not outlive the client
                task.cancel()
            if pending:
                await asyncio.wait(pending, timeout=1)
        if self.session_id:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    self.client.delete(self.url, headers=self._headers()), CLOSE_TIMEOUT_S
                )
        await self.client.aclose()


def _reply_in(message: Any, rid: int) -> dict[str, Any] | None:
    """The reply to request ``rid`` in what came: one message, or a batch of them."""
    for one in message if isinstance(message, list) else [message]:
        if isinstance(one, dict) and "method" not in one and str(one.get("id")) == str(rid):
            return one
    # An error the server could not tie to a request (it did not understand it).
    if isinstance(message, dict) and message.get("id") is None and message.get("error"):
        return message
    return None


def _same_site(old: httpx.URL, new: httpx.URL) -> bool:
    """The same server, or the same name on https after http."""
    if old.host != new.host:
        return False
    same = (old.scheme, old.port) == (new.scheme, new.port)
    return same or (old.scheme == "http" and new.scheme == "https" and new.port is None)


async def _events(response: httpx.Response) -> AsyncIterator[Any]:
    """The JSON messages of an event stream, each as soon as it is whole."""
    data: list[str] = []
    async for line in sse_lines(response.aiter_text()):
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line.strip() and data:
            with contextlib.suppress(ValueError):
                yield json.loads("\n".join(data))
            data = []
    if data:
        with contextlib.suppress(ValueError):
            yield json.loads("\n".join(data))
