"""Which conversation the chat is in: new, resumed, forked, compacted."""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING

from karox6.chat_input import CLEAR_SCREEN
from karox6.tui_text import plain_text

if TYPE_CHECKING:
    from karox6.tui import ChatApp


class Sessions:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat

    def fork(self) -> None:
        chat = self.chat
        old = chat.session
        if not old.messages:
            chat.write("nothing to fork yet: the conversation is empty\n")
            return
        fresh = chat._new_session()
        fresh.take_history(old.messages, old.usage, old.cost_usd, old.session_id)
        chat.session = fresh
        chat.history.forget()
        chat.ahead.start()
        chat.write(
            f"forked: now in {fresh.session_id}, a copy of {old.session_id} "
            f"({len(fresh.messages)} messages)\n"
            + chat.paint("dim", f"  the original is untouched: /resume {old.session_id}")
            + "\n"
        )

    def start_new(self) -> None:
        chat = self.chat
        chat.session = chat._new_session()
        chat.history.forget()
        chat.ahead.start()
        chat.write(f"new session {chat.session.session_id}\n")

    def show_saved(self) -> None:
        chat = self.chat
        from karox6.core.store import recent_sessions

        rows = recent_sessions(chat.config.home, workspace=chat.config.workspace)
        if not rows:
            chat.write("no saved sessions\n")
        for session_id, title in rows:
            mark = "*" if session_id == chat.session.session_id else " "
            # A title is the start of a saved message: none of its control
            # sequences may reach the terminal.
            chat.write(f"{mark} {session_id}  {chat.paint('dim', plain_text(title))}\n")

    def resume(self, arg: str) -> None:
        chat = self.chat
        from karox6.core.store import resume_kwargs

        try:
            kwargs = resume_kwargs(
                chat.config.home,
                arg or "last",
                exclude=chat.session.session_id,
                workspace=chat.config.workspace,
            )
        except (ValueError, FileNotFoundError) as exc:
            chat.write(chat.paint("red", str(exc)) + "\n")
        else:
            chat.session = chat._new_session(**kwargs)
            chat.history.forget()
            chat.ahead.start()
            count = len(chat.session.messages)
            chat.view.replay()
            chat.write(f"resumed {chat.session.session_id} ({count} messages)\n")

    def clear_screen(self) -> None:
        chat = self.chat
        chat.view.end_stream()
        # Clear only the visible screen (not scrollback) and keep the active session.
        chat.write(CLEAR_SCREEN + chat.status.banner())
        if chat._initialize is None and chat.session.messages:
            chat.write(
                chat.paint(
                    "dim",
                    f"session {chat.session.session_id} kept "
                    f"({len(chat.session.messages)} messages); /new starts fresh",
                )
                + "\n"
            )

    async def compact(self, keep: str = "") -> None:
        chat = self.chat
        if len(chat.session.messages) < 3:
            chat.write("nothing to compact yet\n")
            return
        chat.ahead.stop()
        await chat.work.run_turn(
            functools.partial(self._compact_history, keep), "compacting context"
        )
        chat.ahead.start()

    async def _compact_history(self, keep: str = "") -> str:
        chat = self.chat
        from karox6.providers.base import ProviderError

        try:
            events = await chat.session.context.compact(emit=chat.view.show, keep=keep)
        except ProviderError as exc:
            reason = plain_text(str(exc))
            message = f"{chat.glyph['fail']} compaction failed: {reason}"
            chat.write(chat.paint("red", message) + "\n")
            return "error"
        if not events:
            chat.write("nothing to compact\n")
        return "completed"

    async def open_resumed(self) -> bool:
        """``--resume``: load the saved session and show its last exchanges. False: it
        could not be loaded (said here once; the next start makes a new session)."""
        chat = self.chat
        chat.replay_on_start = False
        try:
            await chat._ensure_session()
        except (ValueError, FileNotFoundError) as exc:  # an unknown id: said once here
            chat.write(chat.paint("red", str(exc)) + "\n")
            return False
        chat.view.replay()
        return True
