"""A server that is a program here, spoken to over its input and output."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import sys
from typing import Any

from karox6.lifetime import bind_to_karox, join_karox_job
from karox6.mcp.connection import McpClientError, answer_to, result_of
from karox6.tools.proc import kill_tree

STDERR_TAIL_CHARS = 2_000


class StdioConnection:
    def __init__(self, command: list[str], env: dict[str, str] | None, cwd: str | None) -> None:
        self.command = command
        self.env = env
        self.cwd = cwd
        self.proc: asyncio.subprocess.Process | None = None
        self.stderr_tail = ""
        self._ids = itertools.count(1)
        self._waiting: dict[int, asyncio.Future[Any]] = {}
        self._reader: asyncio.Task[None] | None = None
        self._stderr: asyncio.Task[None] | None = None
        self._replies: set[asyncio.Task[None]] = set()
        self._lock = asyncio.Lock()

    @property
    def alive(self) -> bool:
        """Running and still talking: a closed stdout counts as gone even before the
        exit status arrives."""
        return (
            self.proc is not None
            and self.proc.returncode is None
            and self._reader is not None
            and not self._reader.done()
        )

    async def _settle(self) -> None:
        """Let the stderr reader catch the last words of a server that just died.
        (asyncio.wait neither raises if that task was cancelled nor cancels it.)"""
        if self._stderr is not None and not self._stderr.done():
            await asyncio.wait({self._stderr}, timeout=0.5)

    async def start(self) -> None:
        env = {**os.environ, **(self.env or {})}
        join_karox_job()  # Windows: the server is born in the kill-on-exit job
        self.proc = await asyncio.create_subprocess_exec(
            *self.command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=self.cwd,
            limit=16 * 1024 * 1024,
        )
        bind_to_karox(self.proc.pid)
        self._stderr = asyncio.create_task(self._drain_stderr())
        self._reader = asyncio.create_task(self._read())

    async def _drain_stderr(self) -> None:
        """Keep the end of the server's stderr (quoted when it fails); never block it."""
        assert self.proc is not None
        assert self.proc.stderr is not None
        with contextlib.suppress(Exception):
            while chunk := await self.proc.stderr.read(4096):
                text = self.stderr_tail + chunk.decode("utf-8", "replace")
                self.stderr_tail = text[-STDERR_TAIL_CHARS:]

    def gone(self, what: str) -> McpClientError:
        tail = self.stderr_tail.strip()
        if tail:
            what += f"; its stderr ends with: {tail[-500:]}"
        return McpClientError(what)

    async def _read(self) -> None:
        assert self.proc is not None
        assert self.proc.stdout is not None
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    continue  # servers sometimes log to stdout; ignore non-JSON lines
                if not isinstance(message, dict):
                    continue
                if "method" in message:
                    if "id" in message:  # a request from the server: answer, never ignore
                        task = asyncio.create_task(self._answer(message))
                        self._replies.add(task)
                        task.add_done_callback(self._replies.discard)
                    continue
                rid = message.get("id")
                if isinstance(rid, int | str):
                    future = self._waiting.pop(int(rid) if str(rid).isdecimal() else -1, None)
                    if future is not None and not future.done():
                        future.set_result(message)
        finally:
            await self._settle()
            error = self.gone("server process exited")
            for future in self._waiting.values():
                if not future.done():
                    future.set_exception(error)
            self._waiting.clear()

    async def _answer(self, message: dict[str, Any]) -> None:
        with contextlib.suppress(Exception):
            await self._send(answer_to(message))

    async def _send(self, payload: dict[str, Any]) -> None:
        data = (json.dumps(payload) + "\n").encode("utf-8")
        async with self._lock:
            if not self.alive or self.proc is None or self.proc.stdin is None:
                await self._settle()
                raise self.gone("server process is not running")
            try:
                self.proc.stdin.write(data)
                await self.proc.stdin.drain()
            except (OSError, RuntimeError) as exc:  # the pipe broke: the server just died
                await self._settle()
                raise self.gone("server process exited") from exc

    def _cancel(self, rid: int, reason: str) -> None:
        """Tell the server to drop a request (best effort, without waiting)."""
        if not self.alive or self.proc is None or self.proc.stdin is None:
            return
        note = {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": rid, "reason": reason},
        }
        with contextlib.suppress(Exception):
            self.proc.stdin.write((json.dumps(note) + "\n").encode("utf-8"))

    async def request(self, method: str, params: dict[str, Any], timeout: float) -> Any:
        rid = next(self._ids)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._waiting[rid] = future
        sent = False
        try:
            async with asyncio.timeout(timeout):  # sending counts too: a stuck pipe times out
                await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
                sent = True
                reply = await future
        except (TimeoutError, asyncio.CancelledError) as exc:
            if sent and method != "initialize":  # only requests the server has seen
                timed_out = isinstance(exc, TimeoutError)
                self._cancel(rid, f"timed out after {timeout:g}s" if timed_out else "interrupted")
            raise
        finally:
            self._waiting.pop(rid, None)
        return result_of(reply)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def close(self) -> None:
        proc = self.proc
        try:
            if proc is not None:
                with contextlib.suppress(Exception):
                    if proc.stdin is not None:
                        proc.stdin.close()  # also after an exit: frees the pipe transport
                if proc.returncode is None:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(proc.wait(), 3)
        finally:
            # Runs even if close() itself is cancelled: no process or task is left behind.
            if proc is not None and proc.returncode is None:
                if sys.platform == "win32":
                    # npx.cmd -> cmd.exe -> node: killing the first leaves the server
                    # itself running until KaroX exits.
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(kill_tree, proc.pid)
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            tasks = [t for t in (self._stderr, self._reader, *self._replies) if t is not None]
            for task in tasks:
                task.cancel()
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), 3)
            if tasks:
                await asyncio.wait(tasks, timeout=1)
