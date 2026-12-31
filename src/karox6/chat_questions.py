"""What KaroX asks the user: approvals, answers, keys."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING

from karox6.chat_input import ReadLine, _plain_read
from karox6.tui_text import (
    _plain_text,
)

if TYPE_CHECKING:
    from karox6.tools.base import ApprovalRequest
    from karox6.tui import ChatApp


class Questions:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self._lock = asyncio.Lock()

    async def _ask(self, reader: ReadLine, prompt: str) -> str:
        try:
            if self.chat._display is None:
                return await reader(prompt)
            async with self.chat._display.pause():
                return await reader(prompt)
        except KeyboardInterrupt:
            if not self.chat._turn_running:
                raise
            self.chat._phase = "Stopping"
            self.chat._active_tools.clear()
            raise asyncio.CancelledError from None

    async def read_answer(self, prompt: str) -> str:
        return await self._ask(self.chat._read_answer, prompt)

    async def read_secret(self, prompt: str) -> str:
        return await self._ask(self.chat._read_secret, prompt)

    async def approve(self, request: ApprovalRequest) -> bool:
        async with self._lock:
            return await self._ask_approval(request)

    async def _ask_approval(self, request: ApprovalRequest) -> bool:
        if self.chat.approval_mode == "allow":
            return True
        self.chat.view.end_stream()
        if self.chat._read_answer is _plain_read and not sys.stdin.isatty():
            # The next line of piped input is a message, not an answer to this.
            self.chat.write(
                self.chat.paint("yellow", f"  refused: {_plain_text(request.summary)[:160]}")
                + self.chat.paint("dim", " (nobody to ask; --approve-dangerous allow runs it)")
                + "\n"
            )
            return False
        if self.chat.approval_mode == "deny":
            self.chat.write(
                self.chat.paint("yellow", f"  refused: {_plain_text(request.summary)[:160]}")
                + self.chat.paint("dim", " (/approve ask to be asked)")
                + "\n"
            )
            return False
        self.chat.write(
            self.chat.paint("yellow", f"! {_plain_text(request.reason)}")
            + f"\n  rule: {_plain_text(request.rule)}\n  command: {_plain_text(request.summary)}\n"
        )
        try:
            answer = (await self.read_answer("  Run it? [y/N/a = always] ")).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        if answer in ("a", "always"):
            self.chat.approval_mode = "allow"
            return True
        return answer in ("y", "yes")
