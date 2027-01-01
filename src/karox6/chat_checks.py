"""The final check that goes on after the answer: how it ended, and the turn that repairs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from karox6.core.session import Session
    from karox6.tools.base import ToolResult
    from karox6.tools.finalcheck.later import Later
    from karox6.tui import ChatApp

RUNS = 3  # of one check, when the code changes meanwhile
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

    async def before_turn(self, text: str) -> str | None:
        """What the model is sent for ``text``; None: the turn has become pointless."""
        session = self.chat.session
        if self.wake is not None and session.later is None:
            from karox6.tools.finalcheck.later import Later

            session.later = Later(partial(self._beside, session))
        later = session.later
        if later is None:
            return text
        if found := later.found:
            later.found, later.told = "", found
        later.patient = text == REPAIR and bool(found)
        if later.patient:
            return f"{_ENDED}\n{found}\n\n{_ASK}"
        if found:  # the user wrote first
            session.note_for_model("final_check", f"{_ENDED}\n{found}")
        if text == REPAIR:
            self.chat.write(self.chat.paint("dim", "  the model has the result already") + "\n")
            return None
        return text

    def _beside(self, session: Session, rest: asyncio.Task[ToolResult]) -> None:
        # Models call the check passed and leave out that it goes on: KaroX says it.
        text = "final check: good so far, the remaining tests go on; you hear how they end"
        self.chat.work.say(self.chat.paint("dim", text) + "\n")
        self.chat.work.background(
            "final check, the remaining tests", lambda _job: self._finish(session, rest)
        )

    async def _finish(self, session: Session, rest: asyncio.Task[ToolResult]) -> None:
        later, work = session.later, self.chat.work
        assert later is not None
        try:
            result, runs = await rest, 1
            # An edit after the answer, if only of a comment, must not hide a failure: the
            # check is run again on the code as it is then. That costs no request. A running
            # turn may still edit: what the result is worth shows at its end.
            while True:
                while work.turn_running:
                    await asyncio.sleep(0.2)
                if later.rest is not rest:  # a newer check, or the change was undone
                    return
                if (true := await later.still_true()) or runs == RUNS:
                    break
                rest = await later.again()
                result, runs = await rest, runs + 1
        finally:  # the end of a running turn does it otherwise, or that of a newer check
            if not (work.turn_running or later.running) and session.original is not None:
                await asyncio.to_thread(session.original.drop_tree)
        if session is not self.chat.session or later.rest is not rest:
            return
        if runs > 1 and later.gone:  # the user took the change back, by hand or with git
            self._say("the tests it was about are gone, the code as it is now is not checked")
        elif not true:
            self._say("the code keeps changing, its latest state is not checked")
        else:
            self._ended(later, result)

    def _say(self, text: str) -> None:
        chat = self.chat
        chat.work.say(chat.paint("warning", f"{chat.glyph['warn']} final check: {text}") + "\n")

    def stop(self, later: Later) -> None:
        """The check must not go unfinished without a word: silence looks like a pass."""
        if later.running:
            self._say("stopped, the remaining tests were not finished")
        later.stop()

    def _ended(self, later: Later, result: ToolResult) -> None:
        chat = self.chat
        how = f"{result.meta.get('verdict')}, {result.meta.get('seconds')} s"
        if result.meta.get("final_check"):
            chat.work.say(chat.paint("dim", f"{chat.glyph['ok']} final check {how}") + "\n")
        else:
            chat.work.say(chat.paint("warning", f"{chat.glyph['warn']} final check {how}") + "\n")
            later.found = result.content
            if self.wake is not None:
                self.wake(REPAIR)
