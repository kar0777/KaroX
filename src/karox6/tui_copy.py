"""Copying from the screen: the system clipboard, or the terminal's own (OSC 52)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from karox6.tui_app import FullScreenTui


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class Copying:
    def __init__(self, screen: FullScreenTui, copy: Callable[[str], str] | None) -> None:
        self.screen = screen
        self._copy_fn = copy
        self.tasks: set[asyncio.Task[None]] = set()  # a selection copy in flight

    def copy(self, text: str) -> str:
        """How the selection and ``/copy`` copy: the injected writer, or the real
        system clipboard. This runs in a worker thread; an OSC 52 sequence is written
        to the terminal by the event loop, not from here."""
        if self._copy_fn is not None:
            return self._copy_fn(text)
        from karox6.clipboard import copy_text

        return copy_text(text, emit_osc52=self._emit_osc52)

    def _emit_osc52(self, seq: str) -> None:
        loop = self.screen._loop
        if loop is None or loop is _running_loop():
            self._write_osc52(seq)
        else:
            with contextlib.suppress(RuntimeError):  # the loop closed: the app is gone
                loop.call_soon_threadsafe(self._write_osc52, seq)

    def _write_osc52(self, seq: str) -> None:
        self.screen._app.output.write_raw(seq)
        self.screen._app.output.flush()

    def selection(self, text: str) -> None:
        """Drag released with text under it: put it on the clipboard off the event
        loop (a Windows clipboard call can block on another app's window)."""
        from karox6.clipboard import in_daemon_thread

        async def go() -> None:
            try:
                how = await in_daemon_thread(self.copy, text)
            except Exception as exc:
                self.screen.notice.show(f"copy failed: {exc}", 4.0)
            else:
                via = " via OSC 52" if how == "osc52" else ""
                self.screen.notice.show(f"copied {len(text)} chars{via}")

        task = asyncio.ensure_future(go())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
