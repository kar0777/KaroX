"""A short message on the right of the activity line."""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from karox6.tui_app import FullScreenTui


class Notice:
    def __init__(self, screen: FullScreenTui) -> None:
        self.screen = screen
        self.current: tuple[str, float] | None = None  # (text, until) on the activity line
        self.timer: asyncio.TimerHandle | None = None

    def show(self, text: str, seconds: float = 3.0) -> None:
        """A short message on the right of the activity line ("copied 42 chars")."""
        screen = self.screen
        if screen._closed:
            return
        self.current = (text, time.monotonic() + seconds)
        if self.timer is not None:
            self.timer.cancel()
        with contextlib.suppress(RuntimeError):  # a loop might not be running in a test
            self.timer = asyncio.get_running_loop().call_later(seconds + 0.05, screen.invalidate)
        screen.invalidate()
