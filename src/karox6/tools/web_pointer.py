"""Mouse actions: where a ref or a screenshot's point is, click, drag, scroll; the screenshot."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING, Any

from karox6.browser import picture
from karox6.browser.cdp import BrowserError
from karox6.browser.tab import Tab
from karox6.tools.base import ToolContext, ToolResult, failure, int_arg

if TYPE_CHECKING:
    from karox6.tools.web import BrowserTool

_PLACES = {"top": (0.5, 0.0), "bottom": (0.5, 1.0), "left": (0.0, 0.5), "right": (1.0, 0.5)}


def _spot(box: dict[str, Any], place: str, *, part: bool) -> tuple[float, float] | None:
    """The point of ``box`` a drag starts or ends at, when it is in the view; ``part``:
    else the nearest point of the piece that is."""
    fx, fy = _PLACES.get(place, (0.5, 0.5))
    inset_x, inset_y = min(4.0, box["width"] / 4), min(4.0, box["height"] / 4)
    left, right = box["x"] + inset_x, box["x"] + box["width"] - inset_x
    top, bottom = box["y"] + inset_y, box["y"] + box["height"] - inset_y
    x, y = left + fx * (right - left), top + fy * (bottom - top)
    wide, high = box["view"]
    if 0 <= x < wide and 0 <= y < high:
        return x, y
    low_x, high_x = max(left, 1.0), min(right, wide - 2.0)
    low_y, high_y = max(top, 1.0), min(bottom, high - 2.0)
    if not part or low_x > high_x or low_y > high_y:
        return None
    return min(max(x, low_x), high_x), min(max(y, low_y), high_y)


class Pointer:
    def __init__(self, web: BrowserTool) -> None:
        self.web = web
        self._shot: dict[str, str] = {}  # tab -> its last screenshot: "view", "full" or "ref"

    async def _point(
        self, tab: Tab, x: float, y: float, *, scroll: bool = True
    ) -> tuple[float, float] | ToolResult:
        """Where a point of the last screenshot is in the window now, in CSS pixels. With no
        screenshot of this tab yet it is a point of the window."""
        shot = self._shot.get(tab.target_id, "")
        if shot == "ref":
            return failure(
                "the last screenshot shows one element only, so x and y have no place on the "
                "page: take a screenshot without ref=, or use a ref"
            )
        px, py = x / (tab.shot_scale or 1.0), y / (tab.shot_scale or 1.0)
        where = "[scrollX, scrollY, innerWidth, innerHeight]"
        left, top, width, height = await self.web.chrome.call(tab, where)
        if shot == "full":
            px, py = px - left, py - top
        if not (0 <= px < width and 0 <= py < height) and scroll and shot != "view":
            to = f"scrollTo({{left: {left + px - width / 2}, top: {top + py - height / 2}, "
            now = f"(() => {{ {to}behavior: 'instant'}}); return [scrollX, scrollY]; }})()"
            new_left, new_top = await self.web.chrome.call(tab, now)
            px, py = px + left - new_left, py + top - new_top
        if not (0 <= px < width and 0 <= py < height):
            return failure(
                f"({x:g}, {y:g}) is outside the window ({width:g}x{height:g}): scroll there and "
                "take a screenshot, or use a ref"
            )
        return px, py

    async def _target(
        self, tab: Tab, args: dict[str, Any], *, scroll: bool = True
    ) -> tuple[float, float, str] | ToolResult:
        """The point to act on: a ref's centre, or x,y from the last screenshot."""
        web = self.web
        ref = str(args.get("ref") or "").strip()
        if ref:
            spot = await web.chrome.refs.point(tab, ref)
            if not spot or spot.get("error") == "stale":
                return await web.view.gone(tab, ref)
            if spot.get("error"):
                return failure(f"{ref} is not visible; scroll to it or use another element")
            described = await web.chrome.refs.call(
                tab, ref, f"window.__karox.describe(window.__karox.element({json.dumps(ref)}))"
            )
            note = f" (covered by {spot['covered']})" if spot.get("covered") else ""
            return float(spot["x"]), float(spot["y"]), f"{described}{note}"
        x, y = args.get("x"), args.get("y")
        if isinstance(x, int | float) and isinstance(y, int | float):
            point = await self._point(tab, float(x), float(y), scroll=scroll)
            if isinstance(point, ToolResult):
                return point
            px, py = point
            there = ""
            with contextlib.suppress(BrowserError):
                there = (
                    await web.chrome.call(
                        tab, f"window.__karox.describe(document.elementFromPoint({px}, {py}))"
                    )
                    or ""
                )
            on = f" on {there}" if there else ""
            return px, py, f"the point ({x:g}, {y:g}){on}"
        return failure("give ref= (from the page text) or x= and y= (screenshot pixels)")

    async def click(
        self, tab: Tab, args: dict[str, Any], ctx: ToolContext, *, hover: bool
    ) -> ToolResult:
        web = self.web
        target = await self._target(tab, args)
        if isinstance(target, ToolResult):
            return target
        x, y, what = target
        if hover:
            await web.chrome.input.mouse(tab, "mouseMoved", x, y)
            await web.chrome.settle(tab, budget=1.5)
            return await web.view.page(tab, f"Hovered {what}.")
        if blocked := await web.gates.payment(tab, what, f"click {what}", ctx):
            return blocked
        count = int_arg(args, "count", 1)
        button = str(args.get("button") or "left")
        await web.chrome.input.click(tab, x, y, count=max(1, min(int(count), 3)), button=button)
        await web.chrome.settle(tab, budget=8.0)
        verb = {1: "Clicked", 2: "Double-clicked"}.get(int(count), "Clicked")
        if button != "left":
            verb = f"{button.capitalize()}-clicked"
        return await web.view.page(tab, f"{verb} {what}.")

    async def drag(self, tab: Tab, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        web = self.web
        chrome = web.chrome
        place = str(args.get("place") or "middle")
        ends = [str(args.get(name) or "").strip() for name in ("ref", "to_ref")]
        spots = await self._drag_spots(tab, ends, place)
        if isinstance(spots, ToolResult):
            return spots
        points: list[tuple[float, float]] = []
        names: list[str] = []
        for number, ref in enumerate(ends):
            spot = spots[number]
            if spot is not None:
                named = await chrome.refs.call(
                    tab, ref, f"window.__karox.describe(window.__karox.element({json.dumps(ref)}))"
                )
                names.append(str(named) + (f" ({place})" if number and place != "middle" else ""))
                points.append(spot)
                continue
            target = await self._drag_point(tab, args, number)
            if isinstance(target, ToolResult):
                return target
            points.append(target[:2])
            names.append(target[2])
        what = f"{names[0]} to {names[1]}"
        if blocked := await web.gates.payment(tab, what, f"drag {what}", ctx):
            return blocked
        native = await chrome.input.drag(tab, points[0], points[1])
        await chrome.settle(tab, budget=8.0)
        how = "" if native else " (the page got mouse events; it started no drag and drop)"
        return await web.view.page(tab, f"Dragged {what}{how}.")

    async def _drag_point(
        self, tab: Tab, args: dict[str, Any], number: int
    ) -> tuple[float, float, str] | ToolResult:
        keys = ("to_x", "to_y") if number else ("x", "y")
        if any(args.get(key) is None for key in keys):
            needs = "to_ref= or to_x= and to_y=" if number else "ref= or x= and y="
            return failure(f"drag needs {needs}")
        place_at = {"x": args[keys[0]], "y": args[keys[1]]}
        return await self._target(tab, place_at, scroll=False)

    async def _drag_spots(
        self, tab: Tab, ends: list[str], place: str
    ) -> list[tuple[float, float] | None] | ToolResult:
        """Bring both refs into view together. Screenshot points stay unresolved."""
        web = self.web
        chrome = web.chrome
        spots: list[tuple[float, float] | None] = [None, None]
        for scrolled in (False, True):
            for number, ref in enumerate(ends):
                if ref:
                    box = await chrome.refs.box(tab, ref)
                    if not box:
                        return await web.view.gone(tab, ref)
                    if box["width"] < 1 or box["height"] < 1:
                        return failure(f"{ref} is not visible")
                    spots[number] = _spot(box, place if number else "", part=scrolled)
            if all(spots[n] for n, ref in enumerate(ends) if ref):
                break
            if scrolled or not all(ends):
                # positions of a screenshot hold only while nothing scrolls
                return failure(
                    "both ends of a drag must be in view together: scroll first"
                    + ("" if all(ends) else ", then take the screenshot again")
                )
            for ref in reversed(ends):
                await chrome.refs.call(tab, ref, f"window.__karox.near({json.dumps(ref)})")
        return spots

    async def scroll(self, tab: Tab, args: dict[str, Any]) -> ToolResult:
        web = self.web
        chrome = web.chrome
        ref = str(args.get("ref") or "").strip()
        direction = str(args.get("direction") or "down")
        if ref and not args.get("direction"):
            rect = await chrome.refs.rect(tab, ref)
            if rect is None:
                return failure(f"{ref} is not on the page any more")
            await chrome.settle(tab, budget=1.5)
            return await web.view.page(tab, f"Scrolled {ref} into view.")
        size = await chrome.call(tab, "[innerWidth, innerHeight]")
        amount = int_arg(args, "amount", int(size[1] * 0.8))
        dx, dy = {
            "down": (0, amount),
            "up": (0, -amount),
            "right": (amount, 0),
            "left": (-amount, 0),
        }[direction if direction in ("down", "up", "left", "right") else "down"]
        x, y = size[0] / 2, size[1] / 2
        if ref:
            rect = await chrome.refs.rect(tab, ref)
            if rect:
                x, y = rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] / 2
        elif isinstance(args.get("x"), int | float) and isinstance(args.get("y"), int | float):
            point = await self._point(tab, float(args["x"]), float(args["y"]))
            if isinstance(point, ToolResult):
                return point
            x, y = point
        await chrome.input.mouse(tab, "mouseWheel", x, y, deltaX=dx, deltaY=dy)
        await chrome.settle(tab, budget=2.0)
        return await web.view.page(tab, f"Scrolled {direction}.")

    async def screenshot(self, tab: Tab, args: dict[str, Any]) -> ToolResult:
        chrome = self.web.chrome
        ref = str(args.get("ref") or "").strip()
        clip = None
        if ref:
            clip = await chrome.refs.rect(tab, ref)
            if not clip or clip["width"] < 1 or clip["height"] < 1:
                return failure(f"{ref} is not visible")
            await asyncio.sleep(0.05)
        data = await picture.screenshot(chrome, tab, clip=clip, full=bool(args.get("full")))
        self._shot[tab.target_id] = "ref" if ref else "full" if args.get("full") else "view"
        info = await chrome.call(tab, "[document.title, location.href]")
        what = (
            f"element {ref}"
            if ref
            else ("the whole page" if args.get("full") else "the visible part")
        )
        scale = (
            ""
            if ref or args.get("full") or tab.shot_scale == 1
            else f" (screenshot pixels = {tab.shot_scale:g} x CSS pixels)"
        )
        text = f"Screenshot of {what} of {info[0]!r} ({info[1]}){scale}. The picture follows."
        return ToolResult(text + self.web.view.extras(tab), meta={"image_jpeg": data})
