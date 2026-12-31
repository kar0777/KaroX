"""MCP over stdin and stdout."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from collections.abc import Awaitable, Callable
from typing import Any

from karox6.mcp.protocol import McpServer, parse_error

STDIN_EOF_GRACE_S = 1.0  # clients kill a server ~2 s after closing its stdin


async def serve_stdio(server: McpServer) -> None:
    """Serve one client on stdin/stdout until stdin closes.

    A closed stdin means the client is leaving (and will kill the server within a few
    seconds), so requests still in flight, such as a long-poll, get only a short grace.
    """
    loop = asyncio.get_running_loop()
    lock = asyncio.Lock()
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, OSError, ValueError) as exc:  # no stdin at all (pythonw, ...)
        raise OSError(f"stdin is not readable: {exc}") from None
    incoming: asyncio.Queue[bytes | None] = asyncio.Queue()
    reader = threading.Thread(
        target=_read_stdin, args=(loop, incoming, fd), name="karox-mcp-stdin", daemon=True
    )
    reader.start()

    async def write(payload: Any) -> None:
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    async def lines() -> Any:
        while (line := await incoming.get()) is not None:
            yield line

    await serve_lines(server, lines(), write, grace_s=STDIN_EOF_GRACE_S)


def _read_stdin(
    loop: asyncio.AbstractEventLoop, incoming: asyncio.Queue[bytes | None], fd: int
) -> None:
    """Raw reads of stdin in a daemon thread. A read blocked in an executor job would hold
    up the exit after Ctrl+C or SIGTERM (asyncio.run waits for executor threads), and one
    blocked inside sys.stdin.buffer holds its lock during interpreter shutdown. However
    the thread ends, the stream ends with None: the server never waits for a dead reader."""

    def put(item: bytes | None) -> bool:
        try:
            loop.call_soon_threadsafe(incoming.put_nowait, item)
        except RuntimeError:  # the loop is closed: nobody is listening any more
            return False
        return True

    pending = bytearray()
    try:
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                if pending:
                    put(bytes(pending))
                return
            start = len(pending)
            pending += chunk
            while (end := pending.find(b"\n", start)) >= 0:
                if not put(bytes(pending[:end])):
                    return
                del pending[: end + 1]
                start = 0
    finally:
        put(None)


async def serve_lines(
    server: McpServer,
    lines: Any,
    write: Callable[[Any], Awaitable[None]],
    *,
    grace_s: float | None = None,
) -> None:
    """Handle each JSON-RPC line concurrently (a long-poll must not block other calls).

    When the lines end, requests still running get ``grace_s`` (None: all the time they
    need) and are then cancelled."""
    tasks: set[asyncio.Task[None]] = set()

    async def one(raw: bytes) -> None:
        try:
            message = json.loads(raw)
        except ValueError as exc:
            await write(parse_error(str(exc)))
            return
        if isinstance(message, list):
            replies = [r for r in [await server.handle(m) for m in message] if r is not None]
            if replies:
                await write(replies)
            return
        reply = await server.handle(message)
        if reply is not None:
            await write(reply)

    try:
        async for raw in lines:
            if not raw.strip():
                continue
            task = asyncio.create_task(one(raw))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        if tasks:
            await asyncio.wait(list(tasks), timeout=grace_s)
    finally:  # also when the server itself is cancelled (SIGTERM)
        late = list(tasks)
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)
