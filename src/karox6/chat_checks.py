"""The final check that goes on after the answer: how it ended, and the turn that repairs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

from karox6.chat_jobs import Job

if TYPE_CHECKING:
    from karox6.core.session import Session
    from karox6.tools.base import ToolResult
    from karox6.tui import ChatApp

REPAIR = "repair what the final check found"
_ENDED = "[The final check that went on after your answer has ended. It did not pass:]"
_ASK = (
    "[The user has not written anything. Find out whether your change is the cause, repair it "
    "if so, then say in a few lines what was wrong and what you changed.]"
)


class LaterChecks:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        # Starts a turn as if the user had sent the text; only the full screen can do that
        # while somebody is typing. Without it a check is waited for.
        self.wake: Callable[[str], None] | None = None
        self._found = ""  # the report of a check that did not pass, until a turn takes it

    async def before_turn(self, text: str) -> str | None:
        """What the model is sent for ``text``; None: the turn has become pointless."""
        session = self.chat.session
        if self.wake is not None and session.later is None:
            from karox6.tools.finalcheck.later import Later

            session.later = Later(partial(self._beside, session))
        later, found, self._found = session.later, self._found, ""
        if later is None:
            return text
        if found and not await later.still_true():
            found = ""
        later.patient = text == REPAIR and bool(found)
        if later.patient:
            return f"{_ENDED}\n{found}\n\n{_ASK}"
        if found:  # the user wrote first
            session.note_for_model("final_check", f"{_ENDED}\n{found}")
        return None if text == REPAIR else text

    def _beside(self, session: Session, rest: asyncio.Task[ToolResult]) -> None:
        async def work(_job: Job) -> None:
            try:
                result = await rest
            finally:  # the end of a running turn does it otherwise
                if not self.chat.work.turn_running and session.original is not None:
                    session.original.drop_tree()
            if session is self.chat.session:
                await self._ended(session, result)

        self.chat.work.background("final check, the remaining tests", work)

    async def _ended(self, session: Session, result: ToolResult) -> None:
        chat = self.chat
        how = f"{result.meta.get('verdict')}, {result.meta.get('seconds')} s"
        if session.later is None or not await session.later.still_true():
            text = "final check: the code changed while its tests ran, the result does not count"
            chat.work.say(chat.paint("dim", text) + "\n")
        elif result.meta.get("final_check"):
            chat.work.say(chat.paint("dim", f"{chat.glyph['ok']} final check {how}") + "\n")
        else:
            chat.work.say(chat.paint("warning", f"{chat.glyph['warn']} final check {how}") + "\n")
            self._found = result.content
            if self.wake is not None:
                self.wake(REPAIR)
