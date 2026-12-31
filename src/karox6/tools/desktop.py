"""``desktop``: use the apps on the user's Windows desktop the way the browser tool uses
pages: read a window as text with refs, click, type, choose, scroll; screenshots on demand.

Text comes from UI Automation (what screen readers use), so most apps read as compact
lines instead of pixels. Actions go through the controls' own automation patterns
(Invoke, Toggle, Value, ...) or messages posted to the window: the user's pointer and
keyboard focus are never taken, and the window is never brought to the front.
"""

from __future__ import annotations

import asyncio
from typing import Any

from karox6.tools import png, screen_windows
from karox6.tools.base import ToolContext, ToolResult, failure, int_arg
from karox6.tools.desktop_actions import Actions
from karox6.tools.desktop_consent import Consent
from karox6.tools.desktop_reader import Reader
from karox6.tools.desktop_view import SUSPENDED, DesktopError, Target, stuck
from karox6.tools.desktop_windows import Windows

ACTION_TIMEOUT_S = 30
MAX_WAIT_MS = 20_000  # wait plus the reading after it fit the timeout
SHOT_WIDTH = 1280
ACTIONS = (
    "windows",
    "look",
    "screenshot",
    "click",
    "type",
    "press",
    "select",
    "scroll",
    "wait",
    "close",
)


class DesktopTool:
    name = "desktop"
    description = (
        "Use apps on the user's Windows desktop: read a window as text with a ref per "
        'control ([e5] button "Save"), click, type, press keys, choose from lists, scroll; '
        "a screenshot when the look matters. Works in the background: the user's mouse and "
        "keyboard are never taken and windows are not brought to the front. Start with "
        "action=windows, then look at one. After an action you get only what changed. "
        "Controlling a window is asked once per window."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(ACTIONS),
                "description": "windows: list them; look: read a window as text (the "
                "default window is the one used last); screenshot: an image of it; "
                "click/type/press/select/scroll act on it; wait: let it work, then show "
                "changes; close: ask the window to close",
            },
            "window": {
                "type": "string",
                "description": "w3 from the window list, or part of a title",
            },
            "ref": {"type": "string", "description": "a control's ref from look, e.g. e12"},
            "x": {"type": "integer", "description": "click: x in the latest screenshot"},
            "y": {"type": "integer", "description": "click: y in the latest screenshot"},
            "text": {
                "type": "string",
                "description": "type: the text (replaces a field's text when ref is "
                "given); select: the option",
            },
            "submit": {"type": "boolean", "description": "type: press Enter after"},
            "key": {"type": "string", "description": "press: e.g. Enter, Tab, Escape, F5"},
            "button": {"type": "string", "enum": ["left", "right"]},
            "double": {"type": "boolean", "description": "click: a double click"},
            "direction": {"type": "string", "enum": ["down", "up", "left", "right"]},
            "amount": {"type": "integer", "description": "scroll: pages (default 1)"},
            "find": {"type": "string", "description": "look: only lines containing this"},
            "full": {"type": "boolean", "description": "look: everything, also off-screen"},
            "ms": {"type": "integer", "description": "wait: milliseconds (max 20000)"},
        },
        "required": ["action"],
    }
    read_only = False

    def __init__(self, *, screenshots: bool = True) -> None:
        self.screenshots = screenshots  # off: the user keeps pictures of the screen private
        self._auto: Any = None
        self._lock: asyncio.Lock | None = None
        self.windows = Windows(self)
        self.consent = Consent(self)
        self.reader = Reader(self)
        self.actions = Actions(self)

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            self.consent.paying.clear()
            try:
                return await self._run(args, ctx)
            except DesktopError as exc:
                return failure(str(exc))
            except TimeoutError:
                return failure(
                    f"the window did not answer within {ACTION_TIMEOUT_S} s; the action may "
                    "still happen: look before trying again"
                )

    async def close(self) -> None:
        if self._auto is not None:
            auto, self._auto = self._auto, None
            nodes = [node for target in self.windows.targets.values() for node in target.nodes]
            await asyncio.to_thread(auto.close, nodes)
            self.windows.targets.clear()

    # -- plumbing ----------------------------------------------------------------------

    async def _on(self, work: Any, *args: Any) -> Any:
        """Run on the automation thread (it owns the COM objects and is DPI-aware). The
        time limit is here, not around a whole action: that may wait for the user."""
        if self._auto is None:
            from karox6.desktop.uia import Automation

            self._auto = Automation()
        done = asyncio.to_thread(self._auto.run, work, *args)
        return await asyncio.wait_for(done, ACTION_TIMEOUT_S)

    async def _run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "")
        if action == "windows":
            return ToolResult(await self.windows.listing())
        target = await self.windows.target(str(args.get("window") or "").strip())
        if action == "look":
            text = await self.reader.show(
                target,
                "",
                whole=True,
                find=str(args.get("find") or ""),
                full=bool(args.get("full")),
            )
            return ToolResult(text)
        if action == "screenshot":
            if not self.screenshots:
                return failure("screenshots are turned off here; read the window with look")
            return await self._screenshot(target)
        if action == "wait":
            await asyncio.sleep(min(max(int_arg(args, "ms", 1000), 0), MAX_WAIT_MS) / 1000)
            return ToolResult(await self.reader.show(target, "Waited."), is_error=stuck(target))
        if action not in ACTIONS:
            raise DesktopError(f"unknown action {action!r}; use one of: {', '.join(ACTIONS)}")
        if action != "close" and stuck(target):
            await self.reader.read(target)  # the user may have brought it back meanwhile
            if stuck(target):
                return failure(f'"{target.title}" is suspended: {SUSPENDED}')
        if blocked := await self.consent.window(target, ctx):
            return blocked
        if action == "close":
            from karox6.desktop import win

            await self._on(win.close_window, target.hwnd)
            await asyncio.sleep(0.4)
            return ToolResult(await self.reader.show(target, "Asked the window to close."))
        if action == "click":
            return await self.actions.click(target, args, ctx)
        if action == "type":
            return await self.actions.type(target, args, ctx)
        if action == "press":
            return await self.actions.press(target, args, ctx)
        if action == "select":
            return await self.actions.select(target, args, ctx)
        return await self.actions.scroll(target, args)

    # -- actions -----------------------------------------------------------------------

    async def _screenshot(self, target: Target) -> ToolResult:

        try:
            shot, window = await self._on(screen_windows.capture_handle, target.hwnd, SHOT_WIDTH)
        except png.ScreenError as exc:
            raise DesktopError(str(exc)) from exc
        target.shot = (window.left, window.top, window.width, window.height, shot.width)
        return ToolResult(
            f'Screenshot of "{target.title}": {shot.width}x{shot.height} px (the window is '
            f"{window.width}x{window.height}); give click x and y in this image's pixels.",
            meta={"image_png": shot.png},
        )
