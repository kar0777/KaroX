"""Questions to the user: an answer, a secret, a choice from a list."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, cast

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.formatted_text import StyleAndTextTuples

from karox6.tui_picker import PickState
from karox6.tui_text import (
    _plain_text,
)

if TYPE_CHECKING:
    from karox6.tui_app import FullScreenTui


TYPING_PAUSE_S = 1.0  # without a key before a question takes the keyboard


class Dialogs:
    def __init__(self, ui: FullScreenTui) -> None:
        self.ui = ui
        self.picking: PickState | None = None  # the list being picked from (mode "pick")
        self.pick_future: asyncio.Future[str | None] | None = None
        self.question_prompt: str = ""
        self.secret_prompt: str = ""
        self.question: asyncio.Future[str] | None = None

    async def answer(self, prompt: str) -> str:
        # Someone is in the middle of a word: its last letters and Enter are no answer.
        while self.ui._input_buffer.text and time.monotonic() - self.ui._typed_at < TYPING_PAUSE_S:
            await asyncio.sleep(0.05)
        self.question_prompt = prompt.lstrip() or "> "
        return await self._read("question", self.ui._answer_buffer)

    async def secret(self, prompt: str) -> str:
        self.secret_prompt = prompt.lstrip() or "Secret: "
        return await self._read("secret", self.ui._secret_buffer)

    async def _read(self, mode: str, buffer: Buffer) -> str:
        if self.ui._closed or (self.ui._app_task is not None and self.ui._app_task.done()):
            raise EOFError
        buffer.reset()
        self.ui._transcript.scroll_to_bottom()
        self.ui._set_mode(mode)
        fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self.question = fut
        try:
            return await fut
        finally:
            if self.question is fut:
                self.question = None
            self.ui._set_mode("running" if self.ui._turn_active else "prompt")

    async def pick(
        self,
        title: str,
        items: list[str],
        current: str | None = None,
        *,
        allow_typed: bool = True,
        notes: dict[str, str] | None = None,
    ) -> str | None:
        """A choice from ``items`` (arrows, typing filters, Enter); None on Esc. With
        ``allow_typed``, Enter on a filter that matches nothing returns the typed text."""
        if self.ui._closed or (self.ui._app_task is not None and self.ui._app_task.done()):
            raise EOFError
        self.picking = PickState(title, list(items), current, allow_typed, notes=dict(notes or {}))
        self.ui._pick_buffer.reset()
        self.ui._transcript.scroll_to_bottom()
        self.ui._set_mode("pick")
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str | None] = loop.create_future()
        self.pick_future = fut
        try:
            return await fut
        finally:
            if self.pick_future is fut:
                self.pick_future = None
            self.picking = None
            self.ui._set_mode("running" if self.ui._turn_active else "prompt")

    def filter_changed(self, buffer: Buffer) -> None:
        if self.picking is not None:
            self.picking.set_query(buffer.text)
            self.ui.invalidate()

    def pick_header(self) -> StyleAndTextTuples:
        if self.picking is None:
            return []
        return cast(StyleAndTextTuples, self.picking.header(self.ui._glyph["dot"]))

    def pick_lines(self) -> StyleAndTextTuples:
        if self.picking is None:
            return []
        pointer = self.ui._glyph["prompt"].strip() or ">"
        mark = self.ui._glyph.get("bullet", "*")
        return cast(StyleAndTextTuples, self.picking.lines(pointer, mark))

    def pick_done(self, value: str | None) -> None:
        if self.picking is not None and value is not None:
            self.ui.write(f"  {_plain_text(self.picking.title)}: {_plain_text(value)}\n")
        if self.pick_future is not None and not self.pick_future.done():
            self.pick_future.set_result(value)
