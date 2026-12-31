"""Real mouse and key events."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

from karox6.browser.cdp import BrowserError
from karox6.browser.keys import key_events, typed_events
from karox6.browser.tab import Tab

if TYPE_CHECKING:
    from karox6.browser.chrome import Chrome


def _drag_event(kind: str, at: tuple[float, float], tab: Tab) -> dict[str, Any]:
    return {"type": kind, "x": at[0], "y": at[1], "data": tab.dragged or {}}


class Input:
    def __init__(self, chrome: Chrome) -> None:
        self.chrome = chrome

    async def mouse(self, tab: Tab, kind: str, x: float, y: float, **extra: Any) -> None:
        await self.chrome.send(
            tab, "Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, **extra}
        )

    async def click(
        self, tab: Tab, x: float, y: float, *, count: int = 1, button: str = "left"
    ) -> None:
        await self.mouse(tab, "mouseMoved", x, y)
        for number in range(1, count + 1):
            for kind in ("mousePressed", "mouseReleased"):
                params = {"type": kind, "x": x, "y": y, "button": button, "clickCount": number}
                await self.chrome._unless_dialog(tab, "Input.dispatchMouseEvent", params)

    async def drag(self, tab: Tab, start: tuple[float, float], end: tuple[float, float]) -> bool:
        """Press at ``start``, move to ``end`` as a hand does, release. True when the page
        used the browser's own drag and drop (draggable, dataTransfer), False when it only
        got mouse and pointer events. The system's drag is intercepted: nothing outside
        the page takes part in it."""
        chrome = self.chrome
        await chrome.send(tab, "Input.setInterceptDrags", {"enabled": True})
        tab.dragged = None
        entered = pressed = False
        held: dict[str, Any] = {"button": "left", "buttons": 1}
        at = start

        async def move(x: float, y: float) -> None:
            nonlocal entered, at
            if tab.dialog is not None:
                return  # the page is paused: nothing more is sent to it
            at = (x, y)
            if tab.dragged is None:
                await chrome._unless_dialog(
                    tab, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, **held}
                )
                return
            for kind in ("dragOver",) if entered else ("dragEnter", "dragOver"):
                await chrome._unless_dialog(
                    tab, "Input.dispatchDragEvent", _drag_event(kind, at, tab)
                )
            entered = True

        try:
            await chrome._unless_dialog(
                tab,
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": start[0], "y": start[1]},
            )
            if tab.dialog is not None:
                return False
            pressed = True
            await chrome._unless_dialog(
                tab,
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": start[0], "y": start[1], **held, "clickCount": 1},
            )
            await asyncio.sleep(0.03)
            dx, dy = end[0] - start[0], end[1] - start[1]
            far = max((dx * dx + dy * dy) ** 0.5, 1.0)
            for reach in (3.0, 6.0, 12.0):  # past the threshold where a drag starts
                part = min(reach / far, 1.0)
                await move(start[0] + dx * part, start[1] + dy * part)
                await asyncio.sleep(0.03)
            done = min(12.0 / far, 1.0)
            steps = min(max(int(far / 25), 8), 24) if done < 1.0 else 0
            for number in range(1, steps + 1):
                part = done + (1.0 - done) * number / steps
                await move(start[0] + dx * part, start[1] + dy * part)
                await asyncio.sleep(0.015)
            await asyncio.sleep(0.12)  # the page may have moved things under the pointer
            await move(*end)
            await asyncio.sleep(0.05)
            native = tab.dragged is not None
            if tab.dialog is not None:
                return native
            pressed = False
            if native:
                if not entered:
                    await move(*end)
                await chrome._unless_dialog(
                    tab, "Input.dispatchDragEvent", _drag_event("drop", at, tab)
                )
            else:
                await chrome._unless_dialog(
                    tab,
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "x": end[0],
                        "y": end[1],
                        "button": "left",
                        "clickCount": 1,
                    },
                )
            return native
        finally:
            if pressed:  # ended half way: the button is not left held down
                if tab.dragged is not None:
                    left = ("Input.dispatchDragEvent", _drag_event("dragCancel", at, tab))
                else:
                    up = {"type": "mouseReleased", "x": at[0], "y": at[1], "button": "left"}
                    left = ("Input.dispatchMouseEvent", {**up, "clickCount": 1})
                with contextlib.suppress(BrowserError):
                    await chrome._unless_dialog(tab, *left)
            tab.dragged = None
            with contextlib.suppress(BrowserError):
                await chrome._unless_dialog(tab, "Input.setInterceptDrags", {"enabled": False})

    async def key(self, tab: Tab, combo: str) -> None:
        for event in key_events(combo):
            await self.chrome._unless_dialog(tab, "Input.dispatchKeyEvent", event)

    async def type_key(self, tab: Tab, char: str) -> None:
        """The key press that types ``char``, for whatever has the focus."""
        for event in typed_events(char):
            await self.chrome._unless_dialog(tab, "Input.dispatchKeyEvent", event)
