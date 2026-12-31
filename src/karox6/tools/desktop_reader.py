"""A window read as text, and what an action changed in it."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from karox6.tools.desktop_view import (
    FRAME_ONLY,
    SUSPENDED,
    DesktopError,
    Target,
    clip,
    render,
    stuck,
)
from karox6.tools.web_view import changed_lines

if TYPE_CHECKING:
    from karox6.tools.desktop import DesktopTool

LOOK_CHARS = 6000
FULL_CHARS = 40_000
DIFF_SHARE = 0.6
SETTLE_S = 2.0


class Reader:
    def __init__(self, desktop: DesktopTool) -> None:
        self.desktop = desktop

    async def read(self, target: Target, *, full: bool = False) -> tuple[str, list[str]]:
        from karox6.desktop import uia, win

        if await self.desktop._on(win.hung, target.hwnd):
            raise DesktopError(f'"{target.title}" is not responding; wait and look again')
        try:
            root = await self.desktop._on(self._swap_tree, target)
        except uia.UIAError as exc:
            raise DesktopError(str(exc)) from exc
        target.title = root.name or target.title
        lines = render(root, target, full=full)
        if target.app.lower() == "applicationframehost.exe" and len(target.nodes) <= FRAME_ONLY:
            target.frame_since = target.frame_since or time.monotonic()
            if not stuck(target):
                lines.append(
                    "(This Store app shows only its frame: Windows suspends such apps while "
                    "they are in the background, or it is still starting. Wait a few seconds "
                    "and look again.)"
                )
            else:
                lines.append(f"(Still only the frame: {SUSPENDED})")
        else:
            target.frame_since = None
        size = f"{root.rect[2] - root.rect[0]}x{root.rect[3] - root.rect[1]}"
        app = f" {target.app}" if target.app else ""
        return f'Window: "{target.title}"{app} {size}', lines

    def _swap_tree(self, target: Target) -> Any:
        """On the automation thread: the new tree replaces the old one, which is
        released, even when the call that asked has given up waiting."""
        from karox6.desktop.uia_nodes import release

        root = self.desktop._auto.tree(target.hwnd)
        old, target.nodes = target.nodes, root.walk()
        # Refs point into the old tree until the new one is rendered: none, should the
        # caller have given up before that.
        target.by_ref = {}
        release(old)
        return root

    async def show(
        self, target: Target, said: str, *, whole: bool = False, find: str = "", full: bool = False
    ) -> str:
        """``said``, then the window: whole on a look, else what changed since last. An
        action may well have closed the window: that is an outcome, not an error."""
        from karox6.desktop import win

        before = target.lines
        try:
            if whole:
                header, lines = await self.read(target, full=full)
            else:
                header, lines = await self._settled(target)
        except DesktopError:
            if not said or await self.desktop._on(win.alive, target.hwnd):
                raise
            await self.desktop.windows.forget(target)
            return f'{said}\nThe window "{target.title}" is closed.'
        target.lines = lines
        parts = [said] if said else []
        if header != target.header or whole:
            parts.append(header)
            target.header = header
        if find:
            wanted = find.casefold()
            hits = [line for line in lines if wanted in line.casefold()]
            parts.append("\n".join(hits) if hits else f"(no line contains {find!r})")
            return "\n".join(parts)
        parts.append(_window_changes(before, lines, whole, full))
        if stuck(target) and lines and lines[-1] not in parts[-1]:
            parts.append(lines[-1])  # a suspended app: repeat why nothing happens
        return "\n".join(parts)

    async def _settled(self, target: Target) -> tuple[str, list[str]]:
        """The window once the app has reacted: two reads that agree."""
        await asyncio.sleep(0.1)
        header, lines = await self.read(target)
        waited = 0.1
        while waited < SETTLE_S:
            await asyncio.sleep(0.2)
            waited += 0.2
            header, again = await self.read(target)
            if again == lines:
                break
            lines = again
        return header, lines


def _window_changes(before: list[str], lines: list[str], whole: bool, full: bool) -> str:
    changed = changed_lines(before, lines) if before and not whole else None
    cap = FULL_CHARS if full else LOOK_CHARS
    if changed is None or len("\n".join(changed)) > DIFF_SHARE * len("\n".join(lines)):
        return clip(lines, cap) if lines else "(the window shows no controls)"
    return clip(changed, cap) if changed else "No change in the window."
