"""``/fint``: a second, stronger model reads each finished change, the first one repairs."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from karox6.settings import saved_providers

if TYPE_CHECKING:
    from karox6.core.review import SecondModel
    from karox6.core.session import Session
    from karox6.tui import ChatApp


class Fint:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self.by: SecondModel | None = None

    def choose(self, what: str) -> bool:
        """``what`` from now on. A choice that cannot be used changes nothing but is told."""
        from karox6.second_model import second_model, unknown_name

        chat = self.chat
        try:
            by = second_model(what, chat.config, chat.provider)
        except ValueError as exc:
            chat.write(chat.paint("yellow", f"fint: {what} cannot be used: {exc}") + "\n")
            return False
        self.by = by
        if note := unknown_name(what, by, chat.provider):
            chat.write(chat.paint("yellow", note) + "\n")
        return True

    def attach(self, session: Session) -> None:
        """A session begins (the first one, /new, /resume): the choice goes with it."""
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
            if self.choose(arg):
                self.attach(chat.session)
                await _let_go(old)
        self._show()

    def provider_changed(self) -> None:
        """The first model's server is another one now: a model of the old one is not there."""
        if self.by is not None and self.by.provider is None:
            line = f"fint is off: {self.by.model} was a model of the provider before"
            self.by = None
            self.attach(self.chat.session)
            self.chat.write(self.chat.paint("yellow", line) + "\n")

    def key_changed(self, old: str | None, new: str) -> None:
        """The first model's server has a new key: the second model there used the old one."""
        from karox6.second_model import place

        theirs: Any = self.by.provider if self.by else None
        if theirs is None or place(theirs) != place(self.chat.provider):
            return
        if not theirs.api_key or theirs.api_key == old:
            theirs.api_key = new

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
