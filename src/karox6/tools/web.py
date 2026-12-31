"""``browser``: use the installed Chrome / Edge like a person: open pages, read them as
compact text with element refs, click, type, press keys, take screenshots.

Built for few tokens. A page is read as text (a screenshot only when asked), an action's
result says what changed on the page instead of repeating it, and one tool with an
``action`` keeps the tool list short for KaroX's model and for ChatGPT alike.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from karox6.browser.cdp import BrowserError
from karox6.browser.chrome import Chrome
from karox6.browser.tab import Tab
from karox6.tools.base import PAYMENT, ToolContext, ToolResult, failure, int_arg
from karox6.tools.browser import MADE_EVENTS, MADE_EVENTS_NOTE
from karox6.tools.web_fields import Fields
from karox6.tools.web_files import PageFiles, page_address
from karox6.tools.web_gates import Gates
from karox6.tools.web_pointer import Pointer
from karox6.tools.web_spec import ACTIONS, DESCRIPTION, PARAMETERS, meant
from karox6.tools.web_steps import Steps
from karox6.tools.web_view import PageView

IDLE_CLOSE_S = 15 * 60  # an unused browser is closed (its memory back); logins persist
JS_RESULT_CHARS = 8000
LEAVES = re.compile(r"\b(?:location|history|submit|requestSubmit|open)\b|\bclick\(")
_LEFT = re.compile(
    r"Cannot find context|target navigated or closed|context was destroyed|Promise was collected"
)
_REF = re.compile(r"^(f\d+)?e\d+$")


class BrowserTool:
    name = "browser"
    description = DESCRIPTION
    parameters = PARAMETERS
    read_only = False

    def __init__(self, executable: str, home: Path, *, looked_at: Callable[[], str] = str) -> None:
        self.looked_at = looked_at  # the page page_screenshot showed last
        downloads = Path(os.environ.get("KAROX_DOWNLOADS") or Path.home() / "Downloads")
        self.chrome = Chrome(executable, home / "browser" / "profile", downloads)
        self._lock: asyncio.Lock | None = None
        self._idle: asyncio.TimerHandle | None = None
        self.view = PageView(self)
        self.gates = Gates(self)
        self.pointer = Pointer(self)
        self.files = PageFiles(self)
        self.fields = Fields(self)
        self.steps = Steps(self)

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._idle is not None:
                self._idle.cancel()
            note = ""
            try:
                args = meant(args)
                ready = await self.files.ready(args, ctx)
                if isinstance(ready, ToolResult):
                    return ready
                if note := ready:
                    await self.files.remember()
                result = await self._run(args, ctx)
                result.content = note + result.content
                await self.files.remember()
                if outside := await self.files.close_outside(ctx):
                    return failure(
                        f"{outside} is outside the files allowed here; its tab is closed"
                    )
                return result
            except BrowserError as exc:
                return ToolResult(f"{note}Error: {exc}", is_error=True)
            finally:
                if self.chrome.running:
                    loop = asyncio.get_running_loop()
                    self._idle = loop.call_later(
                        IDLE_CLOSE_S, lambda: asyncio.ensure_future(self._idle_close())
                    )

    async def close(self) -> None:
        await self.chrome.stop()

    async def _idle_close(self) -> None:
        assert self._lock is not None
        async with self._lock:
            await self.chrome.stop()

    async def _run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "")
        if action == "close":
            await self.chrome.stop()
            return ToolResult("The browser is closed.")
        if action in ("show", "hide"):
            return await self._window(action)
        if action == "steps":
            return await self.steps.run(args, ctx)
        tab = await self.chrome.tab()
        if tab.dialog is not None and action not in ("dialog", "tabs", "tab"):
            return failure(
                f"a {tab.dialog['type']} dialog is open: {tab.dialog['message']!r}. "
                "Answer it with action=dialog accept=true|false (text= for a prompt)."
            )
        if action == "open":
            return await self._open(args, ctx)
        found = await self._with_refs(tab, args)
        return found if isinstance(found, ToolResult) else await self._act(action, tab, found, ctx)

    async def _act(
        self, action: str, tab: Tab, args: dict[str, Any], ctx: ToolContext
    ) -> ToolResult:
        """One action on the page in ``tab``."""
        match action:
            case "click" | "hover":
                return await self.pointer.click(tab, args, ctx, hover=action == "hover")
            case "drag":
                return await self.pointer.drag(tab, args, ctx)
            case "type":
                return await self.fields.type(tab, args, ctx)
            case "press":
                return await self.fields.press(tab, args, ctx)
            case "select":
                option = str(args.get("text") or "")
                blocked = await self.gates.payment(tab, option, f"choose {option!r}", ctx)
                return blocked or await self.fields.select(tab, args)
            case "js":
                return await self._js(tab, args, ctx)
            case "dialog":
                return await self._answer(tab, args, ctx)
            case "upload":
                return await self.fields.upload(tab, args, ctx)
        return await self._page_action(action, tab, args)

    async def _page_action(self, action: str, tab: Tab, args: dict[str, Any]) -> ToolResult:
        """Reading and navigating the page without an approval check."""
        match action:
            case "snapshot":
                find, full = str(args.get("find") or ""), bool(args.get("full"))
                return await self.view.page(tab, "", full_page=True, find=find, full=full)
            case "scroll":
                return await self.pointer.scroll(tab, args)
            case "screenshot":
                return await self.pointer.screenshot(tab, args)
            case "back" | "forward":
                return await self._go(tab, action)
            case "reload":
                await self.chrome.send(tab, "Page.reload")
                await self.chrome.settle(tab, budget=15.0)
                return await self.view.page(tab, "Reloaded.", full_page=True)
            case "wait":
                return await self._wait(tab, args)
            case "tabs":
                return ToolResult(self.view.tab_list())
            case "tab" | "close_tab":
                return await self._other_tab(action, args)
            case "console":
                self.view.console_seen[tab.target_id] = tab.console_total
                return ToolResult("\n".join(tab.console) or "No errors or warnings on this page.")
        return failure(f"unknown action {action!r}; one of: {', '.join(ACTIONS)}")

    async def _with_refs(self, tab: Tab, args: dict[str, Any]) -> dict[str, Any] | ToolResult:
        """The arguments with a CSS selector given as ``ref`` turned into the ref it means."""
        for name in ("ref", "to_ref"):
            wanted = str(args.get(name) or "").strip()
            if re.fullmatch(r"\[(f\d+)?e\d+\]", wanted):  # as the page text shows it
                args = {**args, name: wanted[1:-1]}
                continue
            if not wanted or _REF.match(wanted):
                continue
            css = wanted.removeprefix("css=")
            found = await self.chrome.call(tab, f"window.__karox.select({json.dumps(css)})")
            if found.get("error"):
                return failure(f"{name}={wanted!r}: {found['error']}")
            args = {**args, name: found["ref"]}
        return args

    # -- actions ---------------------------------------------------------------------

    async def _window(self, action: str) -> ToolResult:
        chrome = self.chrome
        urls = [p.url for p in chrome.pages.values() if p.url] if chrome.running else []
        await chrome.start(headless=action == "hide", urls=urls or None)
        tab = await chrome.tab()
        await chrome.settle(tab, budget=8.0)
        said = (
            "The browser window is open on the user's screen: ask them to do the step "
            "(log in, solve the CAPTCHA, review the payment), then continue here."
            if action == "show"
            else "The browser runs in the background again."
        )
        return await self.view.page(tab, said, full_page=True)

    async def _go(self, tab: Tab, action: str) -> ToolResult:
        chrome = self.chrome
        history = await chrome.send(tab, "Page.getNavigationHistory")
        index = history.get("currentIndex", 0) + (-1 if action == "back" else 1)
        entries = history.get("entries", [])
        if not 0 <= index < len(entries):
            return failure(f"there is no page to go {action} to")
        await chrome.send(tab, "Page.navigateToHistoryEntry", {"entryId": entries[index]["id"]})
        await chrome.settle(tab, budget=15.0)
        return await self.view.page(tab, f"Went {action}.", full_page=True)

    async def _other_tab(self, action: str, args: dict[str, Any]) -> ToolResult:
        chrome = self.chrome
        targets = list(chrome.pages)
        index = args.get("index")
        if index is None and action == "close_tab" and chrome.current in targets:
            index = targets.index(chrome.current) + 1
        if not isinstance(index, int) or not 1 <= index <= len(targets):
            return failure(f"index must be 1..{len(targets)}\n{self.view.tab_list()}")
        target = targets[index - 1]
        if action == "close_tab":
            await chrome.close_tab(target)
            return ToolResult(f"Closed tab {index}.\n{self.view.tab_list()}")
        tab = await chrome.switch(target)
        return await self.view.page(tab, f"Switched to tab {index}.", full_page=True)

    async def _js(self, tab: Tab, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        chrome = self.chrome
        code = str(args.get("code") or "")
        if not code.strip():
            return failure("js needs code=")
        host = urlsplit(tab.url).hostname or tab.url
        if blocked := await self.gates.script(tab, ctx):
            return blocked
        if (urlsplit(tab.url).hostname or tab.url) != host:
            return failure("the page moved to another site meanwhile; read it again")
        try:
            value = await chrome.scripts.evaluate(tab, code, timeout=30.0)
        except BrowserError as exc:
            if not _LEFT.search(str(exc)):
                raise
            await chrome.settle(tab, budget=8.0)
            said = "The page was loaded again, or left, before the script gave a value."
            return await self.view.page(tab, said, full_page=True)
        text = (
            value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        )
        if len(text) > JS_RESULT_CHARS:
            text = text[:JS_RESULT_CHARS] + f"... ({len(text)} chars in all)"
        if LEAVES.search(code):  # `location.reload()` returns before the page is gone
            await asyncio.sleep(0.1)
            if tab.loading:
                await chrome.settle(tab, budget=8.0)
        note = MADE_EVENTS_NOTE if MADE_EVENTS.search(code) else ""
        return ToolResult(f"Result: {text}" + self.view.extras(tab) + note)

    async def _answer(self, tab: Tab, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        chrome = self.chrome
        if tab.dialog is None:
            return failure("no dialog is open")
        message = str(tab.dialog.get("message") or "")
        if (
            args.get("accept")
            and PAYMENT.search(message)
            and (blocked := await self.gates.payment(tab, message[:120], "accept the dialog", ctx))
        ):
            return blocked
        await chrome.events.answer_dialog(
            tab, accept=bool(args.get("accept")), text=str(args.get("text") or "")
        )
        await chrome.settle(tab)
        return await self.view.page(tab, "Answered the dialog.")

    async def _open(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        url = page_address(args.get("url"), ctx)
        if isinstance(url, ToolResult):
            return url
        chrome = self.chrome
        if args.get("new_tab"):
            tab = await chrome.new_tab("about:blank")
        else:
            tab = await chrome.tab()
        self.files.opened.add(tab.target_id)
        await chrome.goto(tab, url)
        return await self.view.page(tab, "", full_page=True)

    async def _wait(self, tab: Tab, args: dict[str, Any]) -> ToolResult:
        chrome = self.chrome
        wanted = str(args.get("text") or "")
        ms = int_arg(args, "ms", 0)
        if wanted:
            limit = min(max(ms or 10_000, 100), 30_000) / 1000
            deadline = asyncio.get_running_loop().time() + limit
            probe = f"(document.body && document.body.innerText.includes({json.dumps(wanted)}))"
            while asyncio.get_running_loop().time() < deadline:
                with contextlib.suppress(BrowserError):
                    if await chrome.call(tab, probe, timeout=3.0):
                        await chrome.settle(tab, budget=1.0)
                        return await self.view.page(tab, f"{wanted!r} is on the page.")
                await asyncio.sleep(0.2)
            page = await self.view.page(tab, f"{wanted!r} did not appear within {limit:g}s.")
            page.is_error = True  # what was to follow it must not run
            return page
        await asyncio.sleep(min(max(ms, 0), 30_000) / 1000)
        await chrome.settle(tab, budget=2.0)
        return await self.view.page(tab, f"Waited {ms} ms.")
