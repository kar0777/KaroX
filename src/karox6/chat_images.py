"""Pictures of the chat: pasted ones, those named in a message, those waiting for the next one."""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from karox6.chat_features import (
    find_images,
    picture_chip,
    store_image,
)
from karox6.tui_text import (
    _plain_text,
)

if TYPE_CHECKING:
    from karox6.tui import ChatApp


class ImageQueue:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self._pending: list[Path] = []  # pictures waiting for the next message
        self.next: list[Path] | None = None  # set: a sent message's own pictures
        # Pictures a command attached (/paste, or a sent command's draft pictures): they go
        # with the next message whatever its draft holds.
        self._carried: list[Path] = []

    def carry(self) -> None:
        """A command takes no pictures: those of its draft go with the next message."""
        self._carried += self.next or []
        self.next = None

    def attach(self, text: str) -> tuple[str, list[dict[str, str]]]:
        """Pictures for this message: the ones waiting from /paste, then the ones its
        text names. Each is copied into the session; the text keeps an [image N] mark."""
        if self.next is not None:  # its own pictures: the draft's stay put
            pending, self.next = self.next, None
        else:
            pending, self._pending = self._pending, []
        pending, self._carried = [*self._carried, *pending], []
        found = find_images(text, self.chat.session.workspace, already=len(pending))
        for warning in found.warnings:
            self.chat.write(self.chat.paint("yellow", f"  {_plain_text(warning)}") + "\n")
        images: list[dict[str, str]] = []
        labels: list[str] = []
        for path in [*pending, *found.paths]:
            try:
                labels.append(picture_chip(path, len(labels) + 1))
                images.append(store_image(self.chat.session.store.dir, path))
            except OSError as exc:
                labels.pop()
                self.chat.write(self.chat.paint("yellow", f"  skipped {path.name} ({exc})") + "\n")
        if labels:
            self.chat.write(self.chat.paint("dim", "  " + " ".join(labels)) + "\n")
        return found.text, images

    async def paste(self, *, to_draft: bool = True) -> None:
        """Alt+V / Ctrl+V (``to_draft``) or ``/paste``: keep the clipboard's picture for
        the next message."""
        from karox6.clipboard import ClipboardError, grab_image, in_daemon_thread

        if self.chat.adopt_model is not None:  # Alt+V / Ctrl+V come here outside the command loop
            self.chat._no_model_hint()
            return
        await self.chat._ensure_session()
        # Not into the middle of a streamed answer: its chip is in the input box already.
        tell = self.chat.say if self.chat.view.stream == "text" else self.chat.write
        number = len(self._pending) + len(self._carried) + 1
        stamp = time.strftime("%H%M%S")
        target = (
            self.chat.session.store.dir
            / "images"
            / f"clipboard-{stamp}-{number}-{uuid.uuid4().hex[:8]}.png"
        )
        try:
            path = await in_daemon_thread(grab_image, target)
        except ClipboardError as exc:
            tell(self.chat.paint("yellow", f"  {exc}") + "\n")
            return
        except OSError as exc:
            tell(self.chat.paint("red", f"  cannot read the clipboard: {exc}") + "\n")
            return
        (self._pending if to_draft else self._carried).append(path)
        if self.chat.session.model().vision is False:
            tell(
                self.chat.paint("yellow", f"  {self.chat.config.model} takes no pictures: ")
                + self.chat.paint(
                    "yellow", "it gets a note instead (models.json in the KaroX home)"
                )
                + "\n"
            )
        tell(
            self.chat.paint("dim", f"  {picture_chip(path, number)} — goes with your ")
            + self.chat.paint("dim", "next message (/paste or Ctrl+V adds another)")
            + "\n"
        )

    def take_for_next(self, images: list[Path]) -> None:
        """The line read next was sent with these pictures: it takes them instead of
        the ones in the draft being typed now."""
        self.next = list(images)

    @property
    def pending(self) -> list[Path]:
        """The pictures waiting to go with the next message (the UI shows their chips)."""
        return self._pending

    @property
    def carried(self) -> list[Path]:
        """Pictures a command attached; they go with the next message too."""
        return self._carried
