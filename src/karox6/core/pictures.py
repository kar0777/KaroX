"""The pictures of a conversation: which are sent again, and what a refusal of one changes."""

from __future__ import annotations

import contextlib
import shutil
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from karox6.core import events as ev
from karox6.core.config import SessionConfig as SessionConfig  # noqa: PLC0414
from karox6.core.messages import (
    IMAGE_TYPES,
    Message,
    image_note,
)
from karox6.models import bad_picture, image_limit, rejects_images, remember
from karox6.providers.base import (
    ProviderError,
)

if TYPE_CHECKING:
    from karox6.core.session import Session

MAX_TOOL_PICTURES = 4  # per tool result


OLDER_PICTURE = "not resent (older picture; take a new one)"


REFUSED_PICTURE = (
    "not sent: the provider refused it (broken, or too large in pixels or bytes; "
    "scale it down or convert it to see it)"
)


BIG_PICTURES = 3_000_000  # bytes of pictures that can be why a request is too large


MAX_LIVE_PICTURES = 8  # pictures resent with each request before the oldest are retired


KEEP_PICTURES = 4  # how many stay after a trim


def _without_images(messages: list[Message]) -> list[Message]:
    """Copies of ``messages`` with each picture replaced by a line of text: for a model
    that takes none (the stored conversation keeps them)."""
    out: list[Message] = []
    for m in messages:
        if not m.images:
            out.append(m)
            continue
        notes = " ".join(
            image_note(image).replace(
                "is no longer available", "not shown: this model takes no pictures"
            )
            for image in m.images
        )
        out.append(replace(m, images=[], content=f"{m.content}\n{notes}".strip()))
    return out


def _bytes_of(paths: list[str]) -> int:
    total = 0
    for path in paths:
        with contextlib.suppress(OSError):
            total += Path(path).stat().st_size
    return total


def _tool_pictures(messages: list[Message]) -> list[Message]:
    """Tool messages carry text only on the wire (most APIs take no pictures there): the
    pictures of a run of results follow it as one user message."""
    if not any(m.role == "tool" and m.images for m in messages):
        return messages
    out: list[Message] = []
    waiting: list[tuple[str, dict[str, str]]] = []

    def flush() -> None:
        if waiting:
            names = ", ".join(dict.fromkeys(name for name, _ in waiting))
            text = f"[pictures from the tool results above: {names}]"
            out.append(
                Message(
                    "user", text, images=[i for _, i in waiting], meta={"kind": "tool_pictures"}
                )
            )
            waiting.clear()

    for m in messages:
        if m.role == "tool" and m.images:
            out.append(replace(m, images=[]))
            waiting.extend((m.name or "tool", image) for image in m.images)
            continue
        if m.role != "tool":
            flush()
        out.append(m)
    flush()
    return out


class Pictures:
    def __init__(self, session: Session) -> None:
        self.session = session
        # pictures no longer resent, and why (recent, refused)
        self._retired: dict[str, str] = {}
        self.taken: set[str] = set()  # were in a request the provider answered
        self._cap = MAX_LIVE_PICTURES  # lowered when a provider says fewer

    def live(self, messages: list[Message]) -> list[str]:
        paths = [str(image.get("path")) for m in messages for image in m.images]
        return [path for path in paths if path not in self._retired]

    def recent(self, messages: list[Message]) -> list[Message]:
        """Only the newest pictures go out again: every picture in the history was sent
        with every request (50 screenshots made each request tens of MB and thousands of
        tokens). Past MAX_LIVE_PICTURES the oldest are retired down to KEEP_PICTURES at
        once, so the request prefix (and a provider's prompt cache) stays the same between
        trims. The stored conversation keeps them all."""
        live = self.live(messages)
        cap = self._cap
        if len(live) > cap:
            keep = min(KEEP_PICTURES, max(1, cap // 2))
            self._retired.update(dict.fromkeys(live[: len(live) - keep], OLDER_PICTURE))
        if not self._retired:
            return messages
        out: list[Message] = []
        for m in messages:
            gone = [i for i in m.images if str(i.get("path")) in self._retired]
            if not gone:
                out.append(m)
                continue
            notes = " ".join(
                image_note(i).replace("is no longer available", self._retired[str(i.get("path"))])
                for i in gone
            )
            kept = [i for i in m.images if str(i.get("path")) not in self._retired]
            out.append(replace(m, images=kept, content=f"{m.content}\n{notes}".strip()))
        return out

    def too_many(self, exc: ProviderError, emit: Callable[[ev.Event], None]) -> bool:
        """The provider takes at most N pictures per request: resend fewer (the model
        still sees; nothing is remembered as "no pictures")."""
        limit = image_limit(exc.code, str(exc.args[0]))
        if limit is None or limit < 1 or self._cap <= max(1, limit // 2):
            return False
        self._cap = max(1, limit // 2)
        emit(
            ev.Notice(
                kind="no_images",
                text=f"the provider takes at most {limit} pictures per request: only the "
                f"newest {self._cap} are resent",
            )
        )
        return True

    def refused(self, exc: ProviderError, emit: Callable[[ev.Event], None]) -> bool:
        """The provider refused the request for a picture in it (broken, too many pixels) or
        for its size with the pictures: go on without those that were not in a request it
        answered, or without all but the newest. They would fail every later request too."""
        live = self.live(self.session.messages)
        if not live:
            return False
        if bad_picture(exc.code, str(exc.args[0])):
            gone = [path for path in live if path not in self.taken] or live
        elif exc.status == 413 and _bytes_of(live) > BIG_PICTURES:
            gone = live[:-1] or live
        else:
            return False
        self._retired.update(dict.fromkeys(gone, REFUSED_PICTURE))
        self.session.context.input_tokens = self.session.context.cached_tokens = 0
        names = ", ".join(sorted({Path(path).name for path in gone}))
        reason = str(exc.args[0]).strip()[:200]
        emit(ev.Notice(kind="no_images", text=f"left out {names}: {reason}"))
        return True

    def unsupported(self, exc: ProviderError, emit: Callable[[ev.Event], None]) -> bool:
        """The provider said the model takes no pictures: remember it (for this model,
        in the KaroX home) and send without them. Once: a second refusal is an error."""
        if self.session.model().vision is False or not rejects_images(exc.code, str(exc.args[0])):
            return False
        if not any(m.images for m in self.session.messages):
            return False
        server = getattr(self.session.provider, "base_url", None)
        server = server if isinstance(server, str) else None
        remember(self.session.config.home, self.session.config.model, server, vision=False)
        self.session.model_facts = (
            self.session.config.model,
            replace(self.session.model(), vision=False, source="learned"),
        )
        emit(
            ev.Notice(
                kind="no_images",
                text=f"{self.session.config.model} does not take pictures: sent without them "
                "(remembered; models.json in the KaroX home changes it)",
            )
        )
        return True

    def keep(self, pictures: list[Path], meta: dict[str, Any]) -> list[dict[str, str]]:
        """Copy a tool result's pictures into the session (later requests send the same
        bytes whatever happens to the originals); a screenshot arrives as PNG bytes."""
        shot = meta.pop("image_png", None)
        kind = "png"
        if shot is None and isinstance(meta.get("image_jpeg"), bytes | bytearray):
            shot, kind = meta.pop("image_jpeg"), "jpeg"
        if not pictures and not isinstance(shot, bytes | bytearray):
            return []
        folder = self.session.store.dir / "images"
        kept: list[dict[str, str]] = []
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if isinstance(shot, bytes | bytearray):
                suffix = ".jpg" if kind == "jpeg" else ".png"
                target = folder / f"tool-{uuid.uuid4().hex[:12]}{suffix}"
                target.write_bytes(bytes(shot))
                kept.append({"path": str(target), "media_type": f"image/{kind}"})
            for source in pictures[:MAX_TOOL_PICTURES]:
                suffix = source.suffix.lower()
                if suffix not in IMAGE_TYPES:
                    continue
                target = folder / f"tool-{uuid.uuid4().hex[:12]}{suffix}"
                shutil.copyfile(source, target)
                kept.append({"path": str(target), "media_type": IMAGE_TYPES[suffix]})
        except OSError:
            pass  # the text result still says what the picture was
        return kept
