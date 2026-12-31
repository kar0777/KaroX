"""Form fields and the keyboard: type, press, select, upload."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from karox6.browser.tab import Tab
from karox6.tools.base import ApprovalRequest, ToolContext, ToolResult, failure, split_keys

if TYPE_CHECKING:
    from karox6.tools.web import BrowserTool

KEYS_CHARS = 500  # longer text without a ref is inserted at once


class Fields:
    def __init__(self, web: BrowserTool) -> None:
        self.web = web

    async def press(self, tab: Tab, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        web = self.web
        chrome = web.chrome
        key = str(args.get("key") or "")
        key = key.strip() or ("Space" if key else "")
        if not key:
            return failure("press needs key=, e.g. Enter")
        if split_keys(key)[1].lower() in ("enter", "space") and (
            blocked := await web.gates.payment(tab, "", f"press {key}", ctx)
        ):
            return blocked
        await chrome.input.key(tab, key)
        await chrome.settle(tab)
        return await web.view.page(tab, f"Pressed {key}.")

    async def type(self, tab: Tab, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        web = self.web
        text = args.get("text")
        if not isinstance(text, str):
            return failure("type needs text=")
        ref = str(args.get("ref") or "").strip()
        chrome = web.chrome
        what = "the focused element"
        if ref:
            focused = await self._focus(tab, ref, args, ctx)
            if isinstance(focused, ToolResult):
                return focused
            what = focused
        if text and not ref and len(text) <= KEYS_CHARS:
            if blocked := await self._type_keys(tab, text, ctx):
                return blocked
        elif text:
            await chrome.send(tab, "Input.insertText", {"text": text})
        elif ref and not args.get("append"):
            await chrome.input.key(tab, "Delete")  # the selection: the field is now empty
        said = f"Typed {len(text)} character(s) into {what}."
        if args.get("submit"):
            named = what if ref else ""
            if blocked := await web.gates.payment(tab, named, "submit the form", ctx):
                return blocked
            await chrome.input.key(tab, "Enter")
            said = f"Typed into {what} and pressed Enter."
            await chrome.settle(tab, budget=8.0)
        else:
            await chrome.settle(tab, budget=1.5)
        return await web.view.page(tab, said)

    async def _focus(
        self, tab: Tab, ref: str, args: dict[str, Any], ctx: ToolContext
    ) -> str | ToolResult:
        web = self.web
        chrome = web.chrome
        state = await chrome.refs.call(tab, ref, f"window.__karox.focus({json.dumps(ref)})")
        if state == "stale":
            return await web.view.gone(tab, ref)
        what: str = await chrome.refs.call(
            tab, ref, f"window.__karox.describe(window.__karox.element({json.dumps(ref)}))"
        )
        if state != "ok":
            spot = await chrome.refs.point(tab, ref)
            if spot and not spot.get("error"):
                if blocked := await web.gates.payment(tab, what, f"click {what}", ctx):
                    return blocked
                await chrome.input.click(tab, spot["x"], spot["y"])
        if args.get("append"):
            await chrome.input.key(tab, "End")
        return what

    async def _type_keys(self, tab: Tab, text: str, ctx: ToolContext) -> ToolResult | None:
        web = self.web
        chrome = web.chrome
        # no field was named: the page itself may be listening (a grid, a game)
        frames: set[str] = set()
        for char in text.replace("\r\n", "\n").replace("\r", "\n"):
            # Enter or a space presses what has the focus by then (a Tab moves it)
            act = {"\n": "press Enter", " ": "type a space"}.get(char)
            if char == "\t":
                frames.clear()  # something else has the focus now
            known = frames if char == " " else None
            if act and (blocked := await web.gates.payment(tab, "", act, ctx, known)):
                return blocked
            await chrome.input.type_key(tab, char)
            if tab.dialog is not None:
                break
        return None

    async def select(self, tab: Tab, args: dict[str, Any]) -> ToolResult:
        web = self.web
        ref = str(args.get("ref") or "").strip()
        option = str(args.get("text") or "")
        if not ref or not option:
            return failure("select needs ref= (the select) and text= (the option)")
        state = await web.chrome.refs.call(
            tab, ref, f"window.__karox.choose({json.dumps(ref)}, {json.dumps(option)})"
        )
        if state != "ok":
            if state == "not a select":
                return failure(f"{ref} is not a <select>: click it, then click the option")
            return failure(f"{ref}: {state}")
        await web.chrome.settle(tab)
        return await web.view.page(tab, f"Selected {option!r} in {ref}.")

    async def upload(self, tab: Tab, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        web = self.web
        ref = str(args.get("ref") or "").strip()
        paths = args.get("paths") or []
        if not ref or not paths:
            return failure("upload needs ref= (a file input) and paths=[...]")
        files = [ctx.resolve(str(p)) for p in paths]
        missing = [str(f) for f in files if not f.is_file()]
        if missing:
            return failure(f"no such file: {', '.join(missing)}")
        host = await web.gates.owner(tab, ref)
        if not host:
            return failure(f"{ref} is not on the page any more")
        names = ", ".join(f.name for f in files)
        request = ApprovalRequest(
            tool=web.name,
            summary=f"send {names} to {host}",
            rule="browser-upload",
            reason="the files leave this computer for that site",
        )
        if not await ctx.approve(request):
            return ToolResult(
                f"Not done: sending {names} to {host} needs the user's permission.",
                is_error=True,
                meta={"blocked_rule": request.rule},
            )
        if await web.gates.owner(tab, ref) != host:
            return failure(f"{ref} now belongs to another site; read the page again")
        object_id, session = await web.chrome.refs.object(tab, ref)
        if not object_id:
            return failure(f"{ref} is not on the page any more")
        await web.chrome.send(
            tab,
            "DOM.setFileInputFiles",
            {"files": [str(f) for f in files], "objectId": object_id},
            session=session,
        )
        await web.chrome.settle(tab)
        return await web.view.page(tab, f"Chose {len(files)} file(s) in {ref}.")
