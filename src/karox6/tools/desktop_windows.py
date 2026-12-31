"""The windows the model was shown, and which one it means."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from karox6.tools import png, screen_windows, shot
from karox6.tools.desktop_view import DesktopError, Target

if TYPE_CHECKING:
    from karox6.tools.desktop import DesktopTool


class Windows:
    def __init__(self, desktop: DesktopTool) -> None:
        self.desktop = desktop
        self.targets: dict[int, Target] = {}
        self.listed: dict[str, int] = {}
        self.current: int | None = None

    async def listing(self) -> str:

        def listing() -> list[tuple[Any, int, str]]:
            from karox6.desktop import win

            found = []
            for window in screen_windows._win_windows():
                if window.width < 40 or window.height < 20:
                    continue
                pid, app = win.process_of(window.hwnd)
                found.append((window, pid, app))
            return found

        rows = await self.desktop._on(listing)
        if not rows:
            return "No visible windows with a title."
        self.listed = {}
        lines = []
        for index, (window, _pid, app) in enumerate(rows, 1):
            key = f"w{index}"
            self.listed[key] = window.hwnd
            state = " minimized" if window.minimized else ""
            mark = "*" if window.hwnd == self.current else " "
            lines.append(
                f'{mark}[{key}] "{window.title}" {app or "?"} {window.width}x{window.height}{state}'
            )
        return "Windows, topmost first:\n" + "\n".join(lines)

    async def target(self, query: str) -> Target:
        desktop = self.desktop
        from karox6.desktop import win

        hwnd: int | None = None
        if query:
            if re.fullmatch(r"w\d+", query, re.IGNORECASE):
                if not self.listed:
                    await self.listing()
                hwnd = self.listed.get(query.lower())
                if hwnd is None:
                    raise DesktopError(f"no window {query}: list them with action=windows")
            else:
                try:
                    window, _count = shot._find(
                        await desktop._on(screen_windows._win_windows), query
                    )
                except png.ScreenError as exc:
                    raise DesktopError(str(exc)) from exc
                hwnd = window.hwnd
        elif self.current is not None:
            hwnd = self.current
        else:
            raise DesktopError("which window? give window= (list them with action=windows)")
        if not await desktop._on(win.alive, hwnd):
            if hwnd in self.targets:
                await self.forget(self.targets[hwnd])
            raise DesktopError("that window is closed: list the windows again")
        pid, app = await desktop._on(win.process_of, hwnd)
        known = self.targets.get(hwnd)
        if known is not None and known.pid != pid:
            await self.forget(known)
        if hwnd not in self.targets:
            self.targets[hwnd] = Target(hwnd, await desktop._on(win.title_of, hwnd), app, pid)
        self.current = hwnd
        return self.targets[hwnd]

    async def forget(self, target: Target) -> None:
        desktop = self.desktop
        self.targets.pop(target.hwnd, None)
        desktop.consent.allowed.discard((target.hwnd, target.pid))
        if self.current == target.hwnd:
            self.current = None
        if desktop._auto is not None and target.nodes:
            from karox6.desktop.uia_nodes import release

            nodes, target.nodes = target.nodes, []
            await desktop._on(release, nodes)
