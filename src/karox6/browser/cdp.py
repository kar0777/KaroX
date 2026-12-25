"""One DevTools protocol connection: commands with replies, events to listeners, and
flat sessions for the browser's tabs."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from typing import Any

from karox6.browser.ws import ConnectionClosed, WebSocket

Listener = Callable[[str, dict[str, Any], str | None], None]


class BrowserError(Exception):
    pass


class CDPError(BrowserError):
    pass


class CDP:
    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self._next = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.listeners: list[Listener] = []
        self._reader = asyncio.ensure_future(self._read())
        self.closed = False

    @classmethod
    async def connect(cls, url: str) -> CDP:
        return cls(await WebSocket.connect(url))

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        if self.closed:
            raise CDPError("the browser connection is closed")
        self._next += 1
        number = self._next
        message: dict[str, Any] = {"id": number, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[number] = future
        try:
            await self.ws.send(json.dumps(message))
            return await asyncio.wait_for(future, timeout)
        except ConnectionClosed as exc:
            raise CDPError(f"the browser connection ended ({exc})") from exc
        except TimeoutError as exc:
            raise CDPError(f"{method} got no answer within {timeout:.0f}s") from exc
        finally:
            self._pending.pop(number, None)

    async def _read(self) -> None:
        try:
            while True:
                raw = await self.ws.recv()
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                number = message.get("id")
                if number is not None:
                    future = self._pending.get(number)
                    if future is None or future.done():
                        continue
                    if "error" in message:
                        error = message["error"]
                        future.set_exception(CDPError(str(error.get("message") or error)))
                    else:
                        future.set_result(message.get("result") or {})
                    continue
                method = message.get("method")
                if method:
                    for listener in list(self.listeners):
                        with contextlib.suppress(Exception):
                            listener(method, message.get("params") or {}, message.get("sessionId"))
        except (ConnectionClosed, asyncio.CancelledError):
            pass
        finally:
            self.closed = True
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(CDPError("the browser connection ended"))

    async def close(self) -> None:
        self.closed = True
        await self.ws.close()
        self._reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._reader
