"""Elements by the refs of the page text, also inside frames of other sites."""

from __future__ import annotations

import contextlib
import json
import re
from typing import TYPE_CHECKING, Any

from karox6.browser.cdp import BrowserError
from karox6.browser.tab import WORLD, Frame, Tab

if TYPE_CHECKING:
    from karox6.browser.chrome import Chrome

_FRAME_REF = re.compile(r"^(f\d+)e\d+$")


class Refs:
    def __init__(self, chrome: Chrome) -> None:
        self.chrome = chrome
        self.worlds: dict[str, int] = {}  # session -> KaroX's world in its top frame

    async def in_world(
        self, tab: Tab, params: dict[str, Any], *, timeout: float = 15.0, session: str | None = None
    ) -> dict[str, Any]:
        """Runtime.evaluate in KaroX's isolated world of the session's top frame:
        it shares the page's DOM, not its JavaScript, so a page cannot fake what
        KaroX reads (a \"Buy\" button described as \"Continue\")."""
        where = session or tab.session
        for attempt in range(2):
            context = await self._world(tab, where)
            try:
                return await self.chrome.send(
                    tab,
                    "Runtime.evaluate",
                    {**params, "contextId": context},
                    timeout=timeout,
                    session=where,
                )
            except BrowserError as exc:
                # The document changed since: its world went with it.
                self.worlds.pop(where, None)
                if attempt or "context" not in str(exc).lower():
                    raise
        raise AssertionError("unreachable")

    async def _world(self, tab: Tab, session: str) -> int:
        chrome = self.chrome
        context = self.worlds.get(session)
        if context is not None:
            return context
        tree = await chrome.send(tab, "Page.getFrameTree", session=session)
        top = ((tree.get("frameTree") or {}).get("frame") or {}).get("id", "")
        chrome.events.top_frames[session] = top
        made = await chrome.send(
            tab, "Page.createIsolatedWorld", {"frameId": top, "worldName": WORLD}, session=session
        )
        context = int(made["executionContextId"])
        self.worlds[session] = context
        return context

    def _frame_of(self, tab: Tab, ref: str) -> Frame | None:
        match = _FRAME_REF.match(ref)
        if not match:
            return None
        frame = next((f for f in tab.frames.values() if f.prefix == match.group(1)), None)
        if frame is None:
            raise BrowserError(f"{ref} was in a frame that is gone; read the page again")
        return frame

    async def call(self, tab: Tab, ref: str, expression: str) -> Any:
        """``expression`` (about ``ref``) in the document that has the element."""
        frame = self._frame_of(tab, ref)
        return await self.chrome.call(tab, expression, session=frame.session if frame else None)

    async def _offset(
        self, tab: Tab, frame: Frame | None, *, scroll: bool = True
    ) -> tuple[float, float]:
        """Where a frame's document starts in the page's viewport."""
        where = "rect" if scroll else "box"
        x = y = 0.0
        while frame is not None:
            parent = frame.parent_session if frame.parent_session != tab.session else None
            rect = await self.chrome.call(
                tab, f"window.__karox.{where}({json.dumps(frame.parent_ref)})", session=parent
            )
            if not rect:
                raise BrowserError("the frame is not on the page any more")
            x += rect["x"]
            y += rect["y"]
            frame = tab.frames.get(frame.parent_session)
        return x, y

    async def point(self, tab: Tab, ref: str) -> dict[str, Any]:
        frame = self._frame_of(tab, ref)
        dx, dy = await self._offset(tab, frame)
        spot = await self.call(tab, ref, f"window.__karox.point({json.dumps(ref)})")
        if spot and "x" in spot:
            spot["x"] += dx
            spot["y"] += dy
        return spot or {"error": "stale"}

    async def rect(self, tab: Tab, ref: str) -> dict[str, float] | None:
        frame = self._frame_of(tab, ref)
        dx, dy = await self._offset(tab, frame)
        rect: dict[str, float] | None = await self.call(
            tab, ref, f"window.__karox.rect({json.dumps(ref)})"
        )
        if rect:
            rect["x"] += dx
            rect["y"] += dy
        return rect

    async def box(self, tab: Tab, ref: str) -> dict[str, Any] | None:
        """Where the element is now, without scrolling, and the size of the view."""
        dx, dy = await self._offset(tab, self._frame_of(tab, ref), scroll=False)
        box: dict[str, Any] | None = await self.call(
            tab, ref, f"window.__karox.box({json.dumps(ref)})"
        )
        if box:
            box["x"] += dx
            box["y"] += dy
            box["view"] = await self.chrome.call(tab, "[innerWidth, innerHeight]")
        return box

    async def object(self, tab: Tab, ref: str) -> tuple[str, str | None]:
        """The element as a remote object (id, session) for DOM commands."""
        frame = self._frame_of(tab, ref)
        session = frame.session if frame else None
        reply = await self.in_world(
            tab,
            {"expression": f"window.__karox && window.__karox.element({json.dumps(ref)})"},
            session=session,
        )
        return str((reply.get("result") or {}).get("objectId") or ""), session

    async def with_frames(
        self,
        tab: Tab,
        lines: list[str],
        options: dict[str, Any],
        session: str | None = None,
        depth: int = 0,
    ) -> list[str]:
        """``lines`` with each cross-site frame's own lines put under it, indented."""
        out: list[str] = []
        for line in lines:
            out.append(line)
            for match in re.finditer(r"\[((?:f\d+)?e\d+)\] frame \"", line):
                frame = await self._frame_for(tab, match.group(1), session)
                if frame is None or depth >= 2:
                    out[-1] += " (not readable: screenshot it)"
                    continue
                try:
                    sub = await self.chrome.call(
                        tab,
                        f"window.__karox.snapshot({json.dumps(options)})",
                        session=frame.session,
                    )
                except BrowserError:
                    out[-1] += " (still loading)"
                    continue
                inner = await self.with_frames(tab, sub["lines"], options, frame.session, depth + 1)
                out += [f"  {text}" for text in inner] or ["  (the frame shows no text)"]
        return out

    async def _frame_for(self, tab: Tab, ref: str, session: str | None) -> Frame | None:
        object_id = ""
        with contextlib.suppress(BrowserError):
            reply = await self.in_world(
                tab, {"expression": f"window.__karox.element({json.dumps(ref)})"}, session=session
            )
            object_id = (reply.get("result") or {}).get("objectId") or ""
        if not object_id:
            return None
        try:
            node = (
                await self.chrome.send(
                    tab, "DOM.describeNode", {"objectId": object_id}, session=session
                )
            ).get("node") or {}
        except BrowserError:
            return None
        for frame in tab.frames.values():
            if frame.target_id == node.get("frameId"):
                frame.parent_ref = ref
                frame.parent_session = session or tab.session
                return frame
        return None
