"""A model on this computer gets ready while the first message is typed: the server loads it
and it reads KaroX's instructions, which its cache keeps. Without a graphics card that is
half a minute the first answer does not have to wait for."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from karox6.core.messages import Message
from karox6.providers import is_local
from karox6.providers.base import ProviderError

if TYPE_CHECKING:
    from karox6.providers.base import ModelRequest, Provider
    from karox6.tui import ChatApp


class ReadAhead:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self._task: asyncio.Task[None] | None = None
        self._reading: asyncio.Task[Any] | None = None
        self._over = False

    def start(self) -> None:
        if is_local(self.chat.effort_base_url):
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        # What goes wrong here goes wrong with the first message too, and is said there.
        with contextlib.suppress(Exception):
            await self.chat._ensure_session()
            session = self.chat.session
            load = getattr(session.provider, "load", None)
            if load is None:
                return
            request = session.requests.build()
            await load(request.model)
            if self._over:
                return
            self._reading = asyncio.create_task(self._read(session.provider, request))
            await self._reading

    async def _read(self, provider: Provider, request: ModelRequest) -> None:
        """Without a user message: models such as Qwen 3.5 keep their state only at a few
        points of the prompt, one of them four tokens before its end. There it is where the
        first message will begin; behind a message of any length it is useless."""
        request = replace(request, max_output_tokens=1)
        try:
            await provider.complete(request)
        except ProviderError:  # a chat template that insists on a user message
            stand_in = [*request.messages, Message("user", ".")]
            await provider.complete(replace(request, messages=stand_in))

    def stop(self) -> None:
        """The first message is here. What was read so far stays in the server's cache; a
        model that is still being loaded is not stopped, the message needs it as well."""
        self._over = True
        if self._reading is not None:
            self._reading.cancel()

    async def close(self) -> None:
        self.stop()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
