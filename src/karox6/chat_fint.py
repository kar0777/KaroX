"""``/fint``: a second, stronger model reads each finished change, the first one repairs."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from karox6.settings import saved_providers

if TYPE_CHECKING:
    from karox6.core.review import SecondModel
    from karox6.core.session import Session
    from karox6.tui import ChatApp

OFF = ("off", "none", "stop")


class Fint:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self.by: SecondModel | None = None
        self.wanted = ""  # --fint: looked up when the session starts

    def attach(self, session: Session) -> None:
        """A session begins (the first one, /new, /resume): the choice goes with it."""
        if self.wanted:
            from karox6.second_model import second_model

            wanted, self.wanted = self.wanted, ""
            self.by = second_model(wanted, self.chat.config, self.chat.provider)
        session.review.by = self.by

    async def command(self, arg: str) -> None:
        chat = self.chat
        if not arg and chat.picker is not None and (saved := saved_providers()):
            labels = {f"{name}: {row['model']}": name for name, row in saved.items()}
            picked = await chat.picker("Who reads the changes", [*labels, "off"], None)
            if picked is None:
                return
            arg = labels.get(picked, picked)
        if arg:
            old = self.by
            self.by, self.wanted = None, "" if arg.lower() in OFF else arg
            self.attach(chat.session)
            await _let_go(old)
        self._show()

    async def close(self) -> None:
        await _let_go(self.by)

    def _show(self) -> None:
        chat = self.chat
        if self.by is None:
            chat.write("fint: off\n")
            hint = "/fint NAME (a saved provider), NAME/MODEL or MODEL turns it on"
        else:
            where = getattr(self.by.provider or chat.provider, "base_url", "")
            chat.write(f"fint: {self.by.model} reads each finished change ({where})\n")
            hint = "one request a turn, with the changed code and what is around it; /fint off"
        chat.write(chat.paint("dim", f"  {hint}") + "\n")


async def _let_go(by: SecondModel | None) -> None:
    if by is not None and by.provider is not None:
        with contextlib.suppress(Exception):
            await by.provider.aclose()
