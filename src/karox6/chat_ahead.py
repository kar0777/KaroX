"""A model on this computer gets ready while the user types: it is loaded and reads KaroX's
instructions, later the conversation so far, and its cache keeps what it read. Without a
graphics card that is half a minute and more the answer does not have to wait for."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from karox6.addresses import is_local
from karox6.core.messages import Message
from karox6.providers.base import ProviderError

if TYPE_CHECKING:
    from karox6.providers.base import ModelRequest, Provider
    from karox6.tui import ChatApp


# Models such as Qwen 3.5 keep their state only at a few points of a prompt: 4 tokens before
# its end and, in Ollama, 1,024 before that. One of them has to be where the next message
# begins, or a little before.
FILLER = " ." * 1000


class ReadAhead:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self._task: asyncio.Task[None] | None = None
        self._reading: asyncio.Task[Any] | None = None
        self._over = False

    def start(self) -> None:
        """Read what the next message will begin with: at the start, after a finished turn,
        after a change of the model or the conversation."""
        self._drop()
        chat = self.chat
        url = getattr(chat.provider, "base_url", None) or chat.effort_base_url
        if is_local(url):
            self._over, self._reading = False, None
            self._task = asyncio.create_task(self._run())

    def _drop(self) -> None:
        self.stop()
        if self._task is not None:
            self._task.cancel()  # also a model that is still being loaded: another is wanted

    async def _run(self) -> None:
        # What goes wrong here goes wrong with the first message too, and is said there.
        with contextlib.suppress(Exception):
            await self.chat._ensure_session()
            session = self.chat.session
            provider = session.provider
            load = getattr(provider, "load", None)
            if load is None:
                return
            request = session.requests.build()
            await load(request.model)
            if self._over or self._task is not asyncio.current_task():
                return  # the message is here, or another start() took over
            if getattr(provider, "away", False):
                return  # not on this computer after all
            self._reading = asyncio.create_task(self._read(provider, request))
            await self._reading

    async def _read(self, provider: Provider, request: ModelRequest) -> None:
        """A new conversation ends where the first message will begin. A longer one needs a
        message at its end: with it, most templates leave out the thinking before it."""
        request = replace(request, max_output_tokens=1)
        if not request.messages:
            with contextlib.suppress(ProviderError):  # a template that insists on a message
                await provider.complete(request)
                return
        stand_in = [*request.messages, Message("user", FILLER)]
        await provider.complete(replace(request, messages=stand_in))

    def stop(self) -> None:
        """The message is here. What was read so far stays in the server's cache; a
        model that is still being loaded is not stopped, the message needs it as well."""
        self._over = True
        if self._reading is not None:
            self._reading.cancel()

    async def close(self) -> None:
        self._drop()
        left = [t for t in (self._task, self._reading) if t is not None]
        await asyncio.gather(*left, return_exceptions=True)
