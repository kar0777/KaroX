"""Ctrl+C and SIGTERM for a program that runs one event loop."""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Callable, Coroutine
from typing import Any

SIGTERM_EXIT = 143  # 128 + SIGTERM


class Interrupts:
    """Ctrl+C (SIGINT) for a chat, taken before its first frame is painted.

    Python's own handler raises KeyboardInterrupt wherever the main thread happens to be,
    and while a chat starts that is inside the imports. Raised in an `exec` of source text
    (the standard library builds namedtuples and dataclasses that way) it makes the
    interpreter end by the signal although the chat caught it and returned 0; raised in a
    callback it is printed and dropped, and the key is lost; raised in an extension
    module's import it can come out as another error. This handler does not raise there:
    until the event loop runs it only counts the interrupt, and the loop's first step
    ends the start. From then on it cancels the main task, as asyncio's handler does
    (asyncio.run puts that one over Python's default handler only, so not over this
    one), and like it raises KeyboardInterrupt when asked again.
    """

    def __init__(self) -> None:
        import signal

        self.seen = 0
        self._cancel: Callable[[], None] | None = None
        self._previous: Any = signal.getsignal(signal.SIGINT)
        self._installed = False
        if self._previous is None:  # set by other code than Python's: theirs to handle
            return
        if self._previous is signal.SIG_IGN and not (sys.stdin.isatty() and sys.stdout.isatty()):
            return  # started to ignore it and no keyboard of its own: it stays ignored
        try:
            signal.signal(signal.SIGINT, self._on_sigint)
        except ValueError:  # not the main thread
            return
        self._installed = True

    def _on_sigint(self, _signum: int, _frame: Any) -> None:
        self.seen += 1
        if self._cancel is None:
            return
        if self.seen > 1:
            raise KeyboardInterrupt
        self._cancel()

    def attach(self, cancel: Callable[[], None]) -> bool:
        """The event loop runs: an interrupt calls ``cancel`` from now on. True when one
        has come already, and the start ends here."""
        self._cancel = cancel
        return self.seen > 0

    def restore(self) -> None:
        if self._installed:
            import signal

            self._installed = False
            signal.signal(signal.SIGINT, self._previous)


def let_commands_be_interrupted() -> None:
    """A program started in the background of a script (`karox run ... &`) ignores SIGINT, and
    every command it starts inherits that: a test run stopped at its time limit would never
    write its report. A handler that does nothing ignores the signal here only."""
    import signal

    if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
        with contextlib.suppress(ValueError):  # not the main thread
            signal.signal(signal.SIGINT, lambda _signum, _frame: None)


def run_async[T](main_coro: Coroutine[Any, Any, T], interrupts: Interrupts | None = None) -> T:
    """asyncio.run, where SIGTERM (POSIX) stops the program the way Ctrl+C does: the main
    task is cancelled, so `finally` blocks run, child process trees are killed and the
    session is recorded. MCP clients and process managers stop a server with SIGTERM;
    left to Python's default the process just vanished and its commands kept running.
    On Windows CTRL_BREAK (SIGBREAK) is handled the same way: it is how `karox mcp
    --supervise` stops its server, and Python's default ends the process without cleanup
    (a Tailscale route would outlive it). With ``interrupts`` (a chat) Ctrl+C is theirs:
    it cancels the main task and ends as KeyboardInterrupt, as with asyncio's handler."""
    import asyncio
    import signal

    let_commands_be_interrupted()
    terminated = False

    async def guarded() -> T:
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()

        def on_sigterm() -> None:
            nonlocal terminated
            if terminated:  # asked again while cleaning up: stop now (commands go first
                os._exit(SIGTERM_EXIT)  # in the cleanup, so they are already stopped)
            terminated = True
            if task is not None:
                task.cancel()

        if interrupts is not None:

            def on_interrupt() -> None:
                if task is not None:
                    task.cancel()
                with contextlib.suppress(RuntimeError):  # the loop has just been closed
                    loop.call_soon_threadsafe(lambda: None)  # wake a loop that waits for I/O

            if interrupts.attach(on_interrupt):  # Ctrl+C came while the chat was imported
                main_coro.close()
                raise asyncio.CancelledError

        installed = False
        previous: Any = None
        if sys.platform != "win32":
            try:
                loop.add_signal_handler(signal.SIGTERM, on_sigterm)
                installed = True
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        else:

            def on_sigbreak(_signum: int, _frame: Any) -> None:
                on_sigterm()
                loop.call_soon_threadsafe(lambda: None)  # wake a loop that waits for I/O

            with contextlib.suppress(ValueError):  # not the main thread
                previous = signal.signal(signal.SIGBREAK, on_sigbreak)
        try:
            return await main_coro
        finally:
            if installed:
                loop.remove_signal_handler(signal.SIGTERM)
            if sys.platform == "win32" and previous is not None:
                signal.signal(signal.SIGBREAK, previous)

    try:
        result = asyncio.run(guarded())
    except asyncio.CancelledError:
        if terminated:
            raise SystemExit(SIGTERM_EXIT) from None
        if interrupts is not None and interrupts.seen:
            raise KeyboardInterrupt from None
        raise
    if terminated:
        raise SystemExit(SIGTERM_EXIT)
    return result
