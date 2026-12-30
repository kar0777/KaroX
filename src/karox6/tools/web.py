"""``browser``: use the installed Chrome / Edge like a person: open pages, read them as
compact text with element refs, click, type, press keys, take screenshots.

Built for few tokens. A page is read as text (a screenshot only when asked), an action's
result says what changed on the page instead of repeating it, and one tool with an
``action`` keeps the tool list short for KaroX's model and for ChatGPT alike.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import ipaddress
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

from karox6.browser.cdp import BrowserError
from karox6.browser.chrome import Chrome, Tab
from karox6.tools.base import (
    ApprovalRequest,
    ToolArgsError,
    ToolContext,
    ToolResult,
    parse_arguments,
    split_keys,
)
from karox6.tools.browser import MADE_EVENTS, MADE_EVENTS_NOTE

IDLE_CLOSE_S = 15 * 60  # an unused browser is closed (its memory back); logins persist
SNAPSHOT_CHARS = 6000
FULL_CHARS = 40_000
JS_RESULT_CHARS = 8000
LEAVES = re.compile(r"\b(?:location|history|submit|requestSubmit|open)\b|\bclick\(")
KEYS_CHARS = 500  # longer text without a ref is inserted at once
MAX_STEPS = 40  # actions in one call
STEPS_LIMIT_S = 100.0  # no new step starts after this
STEP_CHARS = 1200  # of one step's result
STEPS_CHARS = 16_000
DIFF_SHARE = 0.6  # a diff bigger than this share of the page: show the page instead
ACTIONS = (
    "open",
    "snapshot",
    "click",
    "type",
    "press",
    "select",
    "hover",
    "drag",
    "steps",
    "scroll",
    "screenshot",
    "back",
    "forward",
    "reload",
    "wait",
    "tabs",
    "tab",
    "close_tab",
    "js",
    "console",
    "dialog",
    "upload",
    "show",
    "hide",
    "close",
)
PAGE_TESTS_NOTE = (
    " test url=... code=... (the tests, or the path of their file) runs a file of page tests: "
    "test('name', async ({ page }) => {...}) and expect() as in Playwright (page.click, fill, "
    "keyboard.press, mouse, dragAndDrop, locator, getByText, getByRole, evaluate, reload, "
    "setViewportSize, on('dialog'); expect.soft, toHaveText, toBeCloseTo, ...). Each test "
    "gets the page freshly opened with empty storage. Only failures come back, and what a "
    "test prints with console.log; test.only runs one alone. The file is kept, and "
    "action=test alone runs it again."
)
# Need no page, or bring one themselves.
_PAGELESS = (
    *("open", "tabs", "tab", "close_tab", "back", "forward", "reload"),
    *("dialog", "show", "hide", "close", "test"),
)
# Other names models give an action or an argument.
_MEANT_ACTIONS = {"key": "press", "goto": "open", "navigate": "open", "evaluate": "js"}
_MEANT_ARGS = {"from_ref": "ref", "from_x": "x", "from_y": "y"}
# The local files a page was made from, and which loading of the page this is.
_PAGE_FILES = """[performance.timeOrigin, location.protocol !== 'file:' ? [] : [...new Set([
  location.href, ...[...document.scripts].map(s => s.src),
  ...[...document.styleSheets].map(s => s.href || ''),
  ...performance.getEntriesByType('resource').map(e => e.name)])]
  .filter(u => u.startsWith('file:')).slice(0, 60)]"""
_LEFT = re.compile(
    r"Cannot find context|target navigated or closed|context was destroyed|Promise was collected"
)
# Not single page actions: they do not go into a list of steps.
_NOT_STEPS = ("steps", "show", "hide", "close", "test")
_REF = re.compile(r"^(f\d+)?e\d+$")
# Buttons whose click may spend money or commit to something: asked first.
_PAYMENT = re.compile(
    r"\b(buy|pay|purchase|checkout|check out|place (an )?order|order now|subscribe|"
    r"confirm (and )?pay|donate)\b|оплат|купить|заказать|оформить заказ|подписаться",
    re.IGNORECASE,
)


class BrowserTool:
    name = "browser"
    description = (
        "Use a real web browser (the installed Chrome/Edge, KaroX's own profile: logins "
        "persist). action=open url=... loads a page (http(s), or a workspace .html path); "
        "every page comes back as text, one line per block, with refs for what you can use: "
        '[e5] button "Sign in", [e9] textbox "Email". Act by ref: click, type (text=..., '
        "submit=true presses Enter), select (text=option), hover, upload (paths=[...]); press "
        "key=Enter|Escape|Control+A; scroll direction=down. After an action you get only "
        "what changed on the page. snapshot re-reads it (find=word filters lines, full=true "
        "for all of it); screenshot when the look matters (ref= for one element, full=true "
        "for the page; then click/hover x,y in its pixels for canvas or unlabeled spots). "
        "drag moves the pressed mouse from ref (or x,y) to to_ref (or to_x,to_y). These are "
        "real mouse and key events, unlike events a script makes: use them to check a page "
        "you built. steps=[{action:..., ...}, ...] runs up to 40 actions in one call, e.g. "
        "open, click, type, press, drag and js to read the outcome. "
        "tabs / tab index=N / close_tab; back, forward, reload; wait text=... or ms=...; js "
        "code=... returns a value; console shows page errors; dialog accept=true|false "
        "answers confirm/prompt. Logins, CAPTCHAs and payments: action=show opens a window "
        "for the user to do it, hide goes back to the background. Refs change when the page "
        "reloads: use the latest."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "url": {"type": "string", "description": "open: URL or workspace .html path"},
            "new_tab": {"type": "boolean", "description": "open: in a new tab"},
            "ref": {
                "type": "string",
                "description": "element ref from the page text, e.g. e12, or a CSS selector",
            },
            "text": {
                "type": "string",
                "description": "type: text (without ref: key presses for whatever has the "
                "focus); select: option; wait: text to wait for; dialog: prompt answer",
            },
            "submit": {"type": "boolean", "description": "type: press Enter after"},
            "append": {"type": "boolean", "description": "type: keep the field's text"},
            "key": {
                "type": "string",
                "description": "press: Enter, Tab, Escape, ArrowDown, Control+A, ...",
            },
            "x": {"type": "number", "description": "click/hover/scroll: x in screenshot pixels"},
            "y": {"type": "number", "description": "click/hover/scroll: y in screenshot pixels"},
            "to_ref": {"type": "string", "description": "drag: ref or CSS selector to drop on"},
            "place": {
                "type": "string",
                "enum": ["middle", "top", "bottom", "left", "right"],
                "description": "drag: where on to_ref, near that edge (default middle)",
            },
            "to_x": {"type": "number", "description": "drag: x to drop at, screenshot pixels"},
            "to_y": {"type": "number", "description": "drag: y to drop at, screenshot pixels"},
            "steps": {
                "type": "array",
                "items": {"type": "object"},
                "description": "steps: the actions in order, each with its own arguments; it "
                "stops at the first that fails",
            },
            "count": {"type": "integer", "description": "click: 2 for a double click"},
            "button": {"type": "string", "enum": ["left", "right", "middle"]},
            "direction": {"type": "string", "enum": ["down", "up", "left", "right"]},
            "amount": {
                "type": "integer",
                "description": "scroll: pixels (default most of a screen)",
            },
            "find": {"type": "string", "description": "snapshot: only lines containing this"},
            "full": {
                "type": "boolean",
                "description": "snapshot: the whole page; screenshot: full page",
            },
            "index": {"type": "integer", "description": "tab / close_tab: tab number from tabs"},
            "code": {
                "type": "string",
                "description": "js: an expression or statements; the last value is returned, a "
                "promise is awaited (30 s), so one call can act, wait and return the outcome",
            },
            "accept": {"type": "boolean", "description": "dialog: accept (true) or dismiss"},
            "paths": {"type": "array", "items": {"type": "string"}, "description": "upload: files"},
            "ms": {"type": "integer", "description": "wait: milliseconds (max 30000)"},
        },
        "required": ["action"],
    }
    read_only = False

    def __init__(
        self,
        executable: str,
        home: Path,
        *,
        page_tests: bool = False,
        looked_at: Callable[[], str] = str,
    ) -> None:
        self.looked_at = looked_at  # the page page_screenshot showed last
        self.page_tests = page_tests
        self.actions: tuple[str, ...] = ACTIONS
        if page_tests:  # --page-tests (A/B)
            self.actions = (*ACTIONS, "test")
            self.description += PAGE_TESTS_NOTE
            known = {**self.parameters["properties"]}
            known["action"] = {"type": "string", "enum": list(self.actions)}
            known["code"] = {
                "type": "string",
                "description": known["code"]["description"] + "; test: the test file",
            }
            self.parameters = {**self.parameters, "properties": known}
        self._tested = ""  # the page of the last test action
        self._test_file: Path | None = None  # its tests, when the model keeps the file itself
        downloads = Path(os.environ.get("KAROX_DOWNLOADS") or Path.home() / "Downloads")
        self.chrome = Chrome(executable, home / "browser" / "profile", downloads)
        self._lock: asyncio.Lock | None = None
        self._idle: asyncio.TimerHandle | None = None
        self._console_seen: dict[str, int] = {}
        self._js_allowed: set[str] = set()
        self._shot: dict[str, str] = {}  # tab -> its last screenshot: "view", "full" or "ref"
        self._opened: set[str] = set()  # tabs that got a page by action=open
        # tab -> which loading of its page, and the page's files with their times by then
        self._files: dict[str, tuple[float, dict[str, int]]] = {}

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._idle is not None:
                self._idle.cancel()
            note = ""
            try:
                args = _meant(args)
                ready = await self._ready(args, ctx)
                if isinstance(ready, ToolResult):
                    return ready
                if note := ready:
                    await self._remember_files()
                result = await self._run(args, ctx)
                result.content = note + result.content
                await self._remember_files()
                if outside := await self._close_outside(ctx):
                    return _error(f"{outside} is outside the files allowed here; its tab is closed")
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

    async def _ready(self, args: dict[str, Any], ctx: ToolContext) -> str | ToolResult:
        """The page an action is about. The browser is not page_screenshot: with no page of
        its own yet it opens the one looked at last, and a page whose files have changed
        since is loaded again, or a check would tell of the old one. Says what it did."""
        first = args
        if args.get("action") == "steps":
            steps = args.get("steps")
            first = steps[0] if isinstance(steps, list) and steps else {}
            first = _meant(first) if isinstance(first, dict) else {}
        if first.get("action", "open") in _PAGELESS:
            return ""
        chrome = self.chrome
        tab = await chrome.tab()
        if tab.dialog is not None:
            return ""
        none_yet = tab.url in ("", "about:blank") and tab.target_id not in self._opened
        wanted = ""
        if named := args.get("url") or first.get("url"):
            address = _address(named, ctx)
            if isinstance(address, ToolResult):
                return address
            wanted = "" if _same_page(address, tab.url) else address
        elif none_yet and not (wanted := self.looked_at()):
            return _error("no page is open in the browser: action=open url=... first")
        if wanted:
            await chrome.goto(tab, wanted)
            tab.url = await chrome.call(tab, "location.href")
            why = ": the browser had no page yet" if none_yet else ""
            return f"[opened {tab.url}{why}]\n"
        _loading, files = self._files.get(tab.target_id, (0.0, {}))
        changed = [Path(f).name for f, then in files.items() if _changed_at(f) not in (0, then)]
        if not changed:
            return ""
        await chrome.send(tab, "Page.reload")
        await chrome.settle(tab, budget=15.0)
        return (
            f"[{', '.join(changed[:4])} changed after the browser had loaded the page: it was "
            "loaded again first, so its state and refs are new]\n"
        )

    async def _remember_files(self) -> None:
        """Which files the page came from; their times are kept from the first look at one
        loading of the page, so no later look hides a change."""
        chrome = self.chrome
        tab = chrome.tabs.get(chrome.current or "") if chrome.running else None
        if tab is None or tab.dialog is not None:
            return
        with contextlib.suppress(BrowserError):
            loading, urls = await chrome.call(tab, _PAGE_FILES, timeout=2.0)
            before, known = self._files.get(tab.target_id, (0.0, {}))
            if before != loading:
                known = {}
            for url in urls:
                path = url2pathname(urlsplit(url).path)
                if path not in known:
                    known[path] = _changed_at(path)
            self._files[tab.target_id] = (loading, known)

    async def _close_outside(self, ctx: ToolContext) -> str:
        """A link or script can take a tab from an allowed file to any other: such a
        tab is closed, and its address returned."""
        if not self.chrome.running:
            return ""
        outside = ""
        for target, page in list(self.chrome.pages.items()):
            if not _local_allowed(page.url, ctx):
                outside = page.url
                with contextlib.suppress(BrowserError):
                    await self.chrome.close_tab(target)
        return outside

    async def _idle_close(self) -> None:
        assert self._lock is not None
        async with self._lock:
            await self.chrome.stop()

    async def _run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "")
        chrome = self.chrome
        if action == "close":
            await chrome.stop()
            return ToolResult("The browser is closed.")
        if action in ("show", "hide"):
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
            return await self._page(tab, said, full_page=True)
        if action == "steps":
            return await self._steps(args, ctx)
        if action == "test" and self.page_tests:
            return await self._test(args, ctx)
        tab = await chrome.tab()
        if tab.dialog is not None and action not in ("dialog", "tabs", "tab"):
            return ToolResult(
                f"Error: a {tab.dialog['type']} dialog is open: {tab.dialog['message']!r}. "
                "Answer it with action=dialog accept=true|false (text= for a prompt).",
                is_error=True,
            )
        if action == "open":
            return await self._open(args, ctx)
        for name in ("ref", "to_ref"):
            wanted = str(args.get(name) or "").strip()
            if re.fullmatch(r"\[(f\d+)?e\d+\]", wanted):  # as the page text shows it
                args = {**args, name: wanted[1:-1]}
                continue
            if not wanted or _REF.match(wanted):
                continue
            css = wanted.removeprefix("css=")
            found = await chrome.call(tab, f"window.__karox.select({json.dumps(css)})")
            if found.get("error"):
                return _error(f"{name}={wanted!r}: {found['error']}")
            args = {**args, name: found["ref"]}
        if action == "snapshot":
            return await self._page(
                tab,
                "",
                full_page=True,
                find=str(args.get("find") or ""),
                full=bool(args.get("full")),
            )
        if action in ("click", "hover"):
            return await self._click(tab, args, ctx, hover=action == "hover")
        if action == "drag":
            return await self._drag(tab, args, ctx)
        if action == "type":
            return await self._type(tab, args, ctx)
        if action == "press":
            key = str(args.get("key") or "")
            key = key.strip() or ("Space" if key else "")
            if not key:
                return _error("press needs key=, e.g. Enter")
            if split_keys(key)[1].lower() in ("enter", "space") and (
                blocked := await self._payment_gate(tab, "", f"press {key}", ctx)
            ):
                return blocked
            await chrome.key(tab, key)
            await chrome.settle(tab)
            return await self._page(tab, f"Pressed {key}.")
        if action == "select":
            option = str(args.get("text") or "")
            if blocked := await self._payment_gate(tab, option, f"choose {option!r}", ctx):
                return blocked
            return await self._select(tab, args)
        if action == "scroll":
            return await self._scroll(tab, args)
        if action == "screenshot":
            return await self._screenshot(tab, args)
        if action in ("back", "forward"):
            history = await chrome.send(tab, "Page.getNavigationHistory")
            index = history.get("currentIndex", 0) + (-1 if action == "back" else 1)
            entries = history.get("entries", [])
            if not 0 <= index < len(entries):
                return _error(f"there is no page to go {action} to")
            await chrome.send(tab, "Page.navigateToHistoryEntry", {"entryId": entries[index]["id"]})
            await chrome.settle(tab, budget=15.0)
            return await self._page(tab, f"Went {action}.", full_page=True)
        if action == "reload":
            await chrome.send(tab, "Page.reload")
            await chrome.settle(tab, budget=15.0)
            return await self._page(tab, "Reloaded.", full_page=True)
        if action == "wait":
            return await self._wait(tab, args)
        if action == "tabs":
            return ToolResult(self._tab_list())
        if action in ("tab", "close_tab"):
            targets = list(chrome.pages)
            index = args.get("index")
            if index is None and action == "close_tab" and chrome.current in targets:
                index = targets.index(chrome.current) + 1
            if not isinstance(index, int) or not 1 <= index <= len(targets):
                return _error(f"index must be 1..{len(targets)}\n{self._tab_list()}")
            target = targets[index - 1]
            if action == "close_tab":
                await chrome.close_tab(target)
                return ToolResult(f"Closed tab {index}.\n{self._tab_list()}")
            tab = await chrome.switch(target)
            return await self._page(tab, f"Switched to tab {index}.", full_page=True)
        if action == "js":
            code = str(args.get("code") or "")
            if not code.strip():
                return _error("js needs code=")
            host = urlsplit(tab.url).hostname or tab.url
            if blocked := await self._js_gate(tab, ctx):
                return blocked
            if (urlsplit(tab.url).hostname or tab.url) != host:
                return _error("the page moved to another site meanwhile; read it again")
            try:
                value = await chrome.evaluate(tab, code, timeout=30.0)
            except BrowserError as exc:
                if not _LEFT.search(str(exc)):
                    raise
                await chrome.settle(tab, budget=8.0)
                said = "The page was loaded again, or left, before the script gave a value."
                return await self._page(tab, said, full_page=True)
            text = (
                value
                if isinstance(value, str)
                else json.dumps(value, ensure_ascii=False, default=str)
            )
            if len(text) > JS_RESULT_CHARS:
                text = text[:JS_RESULT_CHARS] + f"... ({len(text)} chars in all)"
            if LEAVES.search(code):  # `location.reload()` returns before the page is gone
                await asyncio.sleep(0.1)
                if tab.loading:
                    await chrome.settle(tab, budget=8.0)
            note = MADE_EVENTS_NOTE if MADE_EVENTS.search(code) else ""
            return ToolResult(f"Result: {text}" + self._extras(tab) + note)
        if action == "console":
            lines = list(tab.console)
            self._console_seen[tab.target_id] = tab.console_total
            return ToolResult("\n".join(lines) if lines else "No errors or warnings on this page.")
        if action == "dialog":
            if tab.dialog is None:
                return _error("no dialog is open")
            message = str(tab.dialog.get("message") or "")
            if (
                args.get("accept")
                and _PAYMENT.search(message)
                and (
                    blocked := await self._payment_gate(
                        tab, message[:120], "accept the dialog", ctx
                    )
                )
            ):
                return blocked
            await chrome.answer_dialog(
                tab, accept=bool(args.get("accept")), text=str(args.get("text") or "")
            )
            await chrome.settle(tab)
            return await self._page(tab, "Answered the dialog.")
        if action == "upload":
            return await self._upload(tab, args, ctx)
        return _error(f"unknown action {action!r}; one of: {', '.join(self.actions)}")

    # -- actions ---------------------------------------------------------------------

    async def _steps(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """Several actions in one call, each through its own checks; the first that fails
        ends the list, and the result says which steps were not done."""
        steps = args.get("steps")
        if isinstance(steps, str):
            with contextlib.suppress(ValueError):
                steps = json.loads(steps)
        if not isinstance(steps, list) or not steps:
            return _error('steps needs steps=[{"action": "click", "ref": "e5"}, ...]')
        if len(steps) > MAX_STEPS:
            return _error(f"at most {MAX_STEPS} steps in one call, got {len(steps)}")
        steps = [_meant(step) if isinstance(step, dict) else step for step in steps]
        known = [a for a in ACTIONS if a not in _NOT_STEPS]
        for number, step in enumerate(steps, 1):
            if not isinstance(step, dict) or step.get("action") not in known:
                return _error(f"step {number} needs action= one of: {', '.join(known)}")
            try:
                steps[number - 1] = parse_arguments(json.dumps(step), self.parameters)
            except ToolArgsError as exc:
                return _error(f"step {number}: {exc}; no step was done")
        loop = asyncio.get_running_loop()
        end = loop.time() + STEPS_LIMIT_S
        out: list[str] = []
        meta: dict[str, Any] = {}
        made_events = False
        failed = False
        for number, step in enumerate(steps, 1):
            if loop.time() > end:
                out.append(f"Stopped after {STEPS_LIMIT_S:.0f}s: steps {number}-{len(steps)} left.")
                failed = True
                break
            try:
                result = await self._run(step, ctx)
            except BrowserError as exc:
                result = ToolResult(f"Error: {exc}", is_error=True)
            if outside := await self._close_outside(ctx):
                result = _error(f"{outside} is outside the files allowed here; its tab is closed")
            text = result.content
            if MADE_EVENTS_NOTE in text:
                made_events, text = True, text.replace(MADE_EVENTS_NOTE, "")
            if len(text) > STEP_CHARS:
                text = text[:STEP_CHARS] + f"... ({len(text)} chars; snapshot shows the page)"
            out.append(f"{number}. {text}")
            if "image_jpeg" in result.meta:
                if "image_jpeg" in meta:
                    out[-1] += " (only the last screenshot of the steps is kept)"
                meta["image_jpeg"] = result.meta["image_jpeg"]
            if result.is_error:
                failed = True
                if "blocked_rule" in result.meta:
                    meta["blocked_rule"] = result.meta["blocked_rule"]
                left = len(steps) - number
                out.append(
                    f"Stopped at step {number}"
                    + (f"; {left} step(s) after it not done." if left else ".")
                    + (" The steps before it are done: do not repeat them." if number > 1 else "")
                )
                break
        body = "\n".join(out)
        if len(body) > STEPS_CHARS:
            half = STEPS_CHARS // 2
            body = f"{body[:half]}\n... ({len(body) - STEPS_CHARS} chars cut)\n{body[-half:]}"
        return ToolResult(
            body + (MADE_EVENTS_NOTE if made_events else ""), is_error=failed, meta=meta
        )

    async def _test(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """Run the session's file of page tests; ``code`` replaces the file."""
        from karox6.browser.page_tests import PageTests

        url = _address(args.get("url") or self._tested, ctx)
        if isinstance(url, ToolResult):
            return url
        if not _on_this_computer(url):
            return _error("tests act without asking: they run on local pages only")
        code = str(args.get("code") or "").strip()
        file = self._test_file or ctx.session_dir / "page.test.js"
        named = "\n" not in code and code.endswith(("js", "ts")) and ctx.resolve(code).is_file()
        trial = 0  # tests kept while a few others are tried
        if named:
            file = self._test_file = ctx.resolve(code)
        elif code:
            kept = _count_tests(file.read_text("utf-8")) if file.is_file() else 0
            if _count_tests(code) * 2 < kept:
                trial = kept
            else:
                self._test_file = None
                file = ctx.session_dir / "page.test.js"
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text(code + "\n", encoding="utf-8", newline="\n")
                ctx.files.observe(file)  # the model wrote it: write may replace it
        elif not file.is_file():
            return _error("test needs code= (the test file) the first time")
        first = not self._tested or bool(code)
        self._tested = url

        def allowed(address: str) -> bool:
            return _on_this_computer(address) and _local_allowed(address, ctx)

        note = ""
        if first:
            note = (
                f"\nThe tests are in {file.as_posix()}: change them there with edit, and run "
                "them again with action=test alone after every change of the page."
            )
        if trial:
            note = (
                f"\nA trial: the {trial} tests kept in {file.as_posix()} are as they were; "
                "action=test alone runs those."
            )
        source = code if trial else file.read_text("utf-8")
        try:
            report = await PageTests(self.chrome, url, source, allowed).run()
        except BrowserError as exc:
            return _error(f"{exc}{note}")
        text = report.text() + note
        return ToolResult(text, meta={"page_tests": report.ok, "seconds": report.seconds})

    async def _open(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        url = _address(args.get("url"), ctx)
        if isinstance(url, ToolResult):
            return url
        chrome = self.chrome
        if args.get("new_tab"):
            tab = await chrome.new_tab("about:blank")
        else:
            tab = await chrome.tab()
        self._opened.add(tab.target_id)
        await chrome.goto(tab, url)
        return await self._page(tab, "", full_page=True)

    async def _gone(self, tab: Tab, ref: str) -> ToolResult:
        """An error for a ref the page no longer has, with the page and its refs now."""
        page = await self._page(tab, "", full_page=True)
        return _error(
            f"{ref} is not on the page any more (it changed): use a ref from the latest page "
            f"text, this one:\n{page.content}"
        )

    async def _point(
        self, tab: Tab, x: float, y: float, *, scroll: bool = True
    ) -> tuple[float, float] | ToolResult:
        """Where a point of the last screenshot is in the window now, in CSS pixels. With no
        screenshot of this tab yet it is a point of the window."""
        shot = self._shot.get(tab.target_id, "")
        if shot == "ref":
            return _error(
                "the last screenshot shows one element only, so x and y have no place on the "
                "page: take a screenshot without ref=, or use a ref"
            )
        px, py = x / (tab.shot_scale or 1.0), y / (tab.shot_scale or 1.0)
        where = "[scrollX, scrollY, innerWidth, innerHeight]"
        left, top, width, height = await self.chrome.call(tab, where)
        if shot == "full":
            px, py = px - left, py - top
        if not (0 <= px < width and 0 <= py < height) and scroll and shot != "view":
            to = f"scrollTo({{left: {left + px - width / 2}, top: {top + py - height / 2}, "
            now = f"(() => {{ {to}behavior: 'instant'}}); return [scrollX, scrollY]; }})()"
            new_left, new_top = await self.chrome.call(tab, now)
            px, py = px + left - new_left, py + top - new_top
        if not (0 <= px < width and 0 <= py < height):
            return _error(
                f"({x:g}, {y:g}) is outside the window ({width:g}x{height:g}): scroll there and "
                "take a screenshot, or use a ref"
            )
        return px, py

    async def _target(
        self, tab: Tab, args: dict[str, Any], *, scroll: bool = True
    ) -> tuple[float, float, str] | ToolResult:
        """The point to act on: a ref's centre, or x,y from the last screenshot."""
        ref = str(args.get("ref") or "").strip()
        if ref:
            spot = await self.chrome.ref_point(tab, ref)
            if not spot or spot.get("error") == "stale":
                return await self._gone(tab, ref)
            if spot.get("error"):
                return _error(f"{ref} is not visible; scroll to it or use another element")
            described = await self.chrome.on_ref(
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
                    await self.chrome.call(
                        tab, f"window.__karox.describe(document.elementFromPoint({px}, {py}))"
                    )
                    or ""
                )
            on = f" on {there}" if there else ""
            return px, py, f"the point ({x:g}, {y:g}){on}"
        return _error("give ref= (from the page text) or x= and y= (screenshot pixels)")

    async def _click(
        self, tab: Tab, args: dict[str, Any], ctx: ToolContext, *, hover: bool
    ) -> ToolResult:
        target = await self._target(tab, args)
        if isinstance(target, ToolResult):
            return target
        x, y, what = target
        if hover:
            await self.chrome.mouse(tab, "mouseMoved", x, y)
            await self.chrome.settle(tab, budget=1.5)
            return await self._page(tab, f"Hovered {what}.")
        if blocked := await self._payment_gate(tab, what, f"click {what}", ctx):
            return blocked
        count = _int(args, "count", 1)
        button = str(args.get("button") or "left")
        await self.chrome.click(tab, x, y, count=max(1, min(int(count), 3)), button=button)
        await self.chrome.settle(tab, budget=8.0)
        verb = {1: "Clicked", 2: "Double-clicked"}.get(int(count), "Clicked")
        if button != "left":
            verb = f"{button.capitalize()}-clicked"
        return await self._page(tab, f"{verb} {what}.")

    async def _drag(self, tab: Tab, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        chrome = self.chrome
        place = str(args.get("place") or "middle")
        ends = [str(args.get(name) or "").strip() for name in ("ref", "to_ref")]
        spots: list[tuple[float, float] | None] = [None, None]
        for scrolled in (False, True):
            for number, ref in enumerate(ends):
                if ref:
                    box = await chrome.ref_box(tab, ref)
                    if not box:
                        return await self._gone(tab, ref)
                    if box["width"] < 1 or box["height"] < 1:
                        return _error(f"{ref} is not visible")
                    spots[number] = _spot(box, place if number else "", part=scrolled)
            if all(spots[n] for n, ref in enumerate(ends) if ref):
                break
            if scrolled or not all(ends):
                # positions of a screenshot hold only while nothing scrolls
                return _error(
                    "both ends of a drag must be in view together: scroll first"
                    + ("" if all(ends) else ", then take the screenshot again")
                )
            for ref in reversed(ends):
                await chrome.on_ref(tab, ref, f"window.__karox.near({json.dumps(ref)})")
        points: list[tuple[float, float]] = []
        names: list[str] = []
        for number, ref in enumerate(ends):
            spot = spots[number]
            if spot is not None:
                named = await chrome.on_ref(
                    tab, ref, f"window.__karox.describe(window.__karox.element({json.dumps(ref)}))"
                )
                names.append(str(named) + (f" ({place})" if number and place != "middle" else ""))
                points.append(spot)
                continue
            keys = ("to_x", "to_y") if number else ("x", "y")
            if any(args.get(key) is None for key in keys):
                needs = "to_ref= or to_x= and to_y=" if number else "ref= or x= and y="
                return _error(f"drag needs {needs}")
            place_at = {"x": args[keys[0]], "y": args[keys[1]]}
            target = await self._target(tab, place_at, scroll=False)
            if isinstance(target, ToolResult):
                return target
            points.append(target[:2])
            names.append(target[2])
        what = f"{names[0]} to {names[1]}"
        if blocked := await self._payment_gate(tab, what, f"drag {what}", ctx):
            return blocked
        native = await chrome.drag(tab, points[0], points[1])
        await chrome.settle(tab, budget=8.0)
        how = "" if native else " (the page got mouse events; it started no drag and drop)"
        return await self._page(tab, f"Dragged {what}{how}.")

    async def _type(self, tab: Tab, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        text = args.get("text")
        if not isinstance(text, str):
            return _error("type needs text=")
        ref = str(args.get("ref") or "").strip()
        chrome = self.chrome
        what = "the focused element"
        if ref:
            state = await chrome.on_ref(tab, ref, f"window.__karox.focus({json.dumps(ref)})")
            if state == "stale":
                return await self._gone(tab, ref)
            what = await chrome.on_ref(
                tab, ref, f"window.__karox.describe(window.__karox.element({json.dumps(ref)}))"
            )
            if state != "ok":
                spot = await chrome.ref_point(tab, ref)
                if spot and not spot.get("error"):
                    if blocked := await self._payment_gate(tab, what, f"click {what}", ctx):
                        return blocked
                    await chrome.click(tab, spot["x"], spot["y"])
            if args.get("append"):
                await chrome.key(tab, "End")
        if text and not ref and len(text) <= KEYS_CHARS:
            # no field was named: the page itself may be listening (a grid, a game)
            frames: set[str] = set()
            for char in text.replace("\r\n", "\n").replace("\r", "\n"):
                # Enter or a space presses what has the focus by then (a Tab moves it)
                act = {"\n": "press Enter", " ": "type a space"}.get(char)
                if char == "\t":
                    frames.clear()  # something else has the focus now
                known = frames if char == " " else None
                if act and (blocked := await self._payment_gate(tab, "", act, ctx, known)):
                    return blocked
                await chrome.type_key(tab, char)
                if tab.dialog is not None:
                    break
        elif text:
            await chrome.send(tab, "Input.insertText", {"text": text})
        elif ref and not args.get("append"):
            await chrome.key(tab, "Delete")  # the selection: the field is now empty
        said = f"Typed {len(text)} character(s) into {what}."
        if args.get("submit"):
            named = what if ref else ""
            if blocked := await self._payment_gate(tab, named, "submit the form", ctx):
                return blocked
            await chrome.key(tab, "Enter")
            said = f"Typed into {what} and pressed Enter."
            await chrome.settle(tab, budget=8.0)
        else:
            await chrome.settle(tab, budget=1.5)
        return await self._page(tab, said)

    async def _select(self, tab: Tab, args: dict[str, Any]) -> ToolResult:
        ref = str(args.get("ref") or "").strip()
        option = str(args.get("text") or "")
        if not ref or not option:
            return _error("select needs ref= (the select) and text= (the option)")
        state = await self.chrome.on_ref(
            tab, ref, f"window.__karox.choose({json.dumps(ref)}, {json.dumps(option)})"
        )
        if state != "ok":
            if state == "not a select":
                return _error(f"{ref} is not a <select>: click it, then click the option")
            return _error(f"{ref}: {state}")
        await self.chrome.settle(tab)
        return await self._page(tab, f"Selected {option!r} in {ref}.")

    async def _scroll(self, tab: Tab, args: dict[str, Any]) -> ToolResult:
        chrome = self.chrome
        ref = str(args.get("ref") or "").strip()
        direction = str(args.get("direction") or "down")
        if ref and not args.get("direction"):
            rect = await chrome.ref_rect(tab, ref)
            if rect is None:
                return _error(f"{ref} is not on the page any more")
            await chrome.settle(tab, budget=1.5)
            return await self._page(tab, f"Scrolled {ref} into view.")
        size = await chrome.call(tab, "[innerWidth, innerHeight]")
        amount = _int(args, "amount", int(size[1] * 0.8))
        dx, dy = {
            "down": (0, amount),
            "up": (0, -amount),
            "right": (amount, 0),
            "left": (-amount, 0),
        }[direction if direction in ("down", "up", "left", "right") else "down"]
        x, y = size[0] / 2, size[1] / 2
        if ref:
            rect = await chrome.ref_rect(tab, ref)
            if rect:
                x, y = rect["x"] + rect["width"] / 2, rect["y"] + rect["height"] / 2
        elif isinstance(args.get("x"), int | float) and isinstance(args.get("y"), int | float):
            point = await self._point(tab, float(args["x"]), float(args["y"]))
            if isinstance(point, ToolResult):
                return point
            x, y = point
        await chrome.mouse(tab, "mouseWheel", x, y, deltaX=dx, deltaY=dy)
        await chrome.settle(tab, budget=2.0)
        return await self._page(tab, f"Scrolled {direction}.")

    async def _screenshot(self, tab: Tab, args: dict[str, Any]) -> ToolResult:
        chrome = self.chrome
        ref = str(args.get("ref") or "").strip()
        clip = None
        if ref:
            clip = await chrome.ref_rect(tab, ref)
            if not clip or clip["width"] < 1 or clip["height"] < 1:
                return _error(f"{ref} is not visible")
            await asyncio.sleep(0.05)
        data = await chrome.screenshot(tab, clip=clip, full=bool(args.get("full")))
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
        return ToolResult(text + self._extras(tab), meta={"image_jpeg": data})

    async def _wait(self, tab: Tab, args: dict[str, Any]) -> ToolResult:
        chrome = self.chrome
        wanted = str(args.get("text") or "")
        ms = _int(args, "ms", 0)
        if wanted:
            limit = min(max(ms or 10_000, 100), 30_000) / 1000
            deadline = asyncio.get_running_loop().time() + limit
            probe = f"(document.body && document.body.innerText.includes({json.dumps(wanted)}))"
            while asyncio.get_running_loop().time() < deadline:
                with contextlib.suppress(BrowserError):
                    if await chrome.call(tab, probe, timeout=3.0):
                        await chrome.settle(tab, budget=1.0)
                        return await self._page(tab, f"{wanted!r} is on the page.")
                await asyncio.sleep(0.2)
            page = await self._page(tab, f"{wanted!r} did not appear within {limit:g}s.")
            page.is_error = True  # what was to follow it must not run
            return page
        await asyncio.sleep(min(max(ms, 0), 30_000) / 1000)
        await chrome.settle(tab, budget=2.0)
        return await self._page(tab, f"Waited {ms} ms.")

    async def _upload(self, tab: Tab, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        ref = str(args.get("ref") or "").strip()
        paths = args.get("paths") or []
        if not ref or not paths:
            return _error("upload needs ref= (a file input) and paths=[...]")
        files = [ctx.resolve(str(p)) for p in paths]
        missing = [str(f) for f in files if not f.is_file()]
        if missing:
            return _error(f"no such file: {', '.join(missing)}")
        host = await self._owner(tab, ref)
        if not host:
            return _error(f"{ref} is not on the page any more")
        names = ", ".join(f.name for f in files)
        request = ApprovalRequest(
            tool=self.name,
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
        if await self._owner(tab, ref) != host:
            return _error(f"{ref} now belongs to another site; read the page again")
        object_id, session = await self.chrome.ref_object(tab, ref)
        if not object_id:
            return _error(f"{ref} is not on the page any more")
        await self.chrome.send(
            tab,
            "DOM.setFileInputFiles",
            {"files": [str(f) for f in files], "objectId": object_id},
            session=session,
        )
        await self.chrome.settle(tab)
        return await self._page(tab, f"Chose {len(files)} file(s) in {ref}.")

    async def _owner(self, tab: Tab, ref: str) -> str:
        """The site of the document that holds ``ref`` (a frame's, not the page's)."""
        expression = (
            f"(() => {{ const el = window.__karox.element({json.dumps(ref)}); "
            "if (!el) return ''; const at = el.ownerDocument.location; "
            "return at.hostname || at.href; })()"
        )
        try:
            return str(await self.chrome.on_ref(tab, ref, expression) or "")
        except BrowserError:
            return ""

    async def _js_gate(self, tab: Tab, ctx: ToolContext) -> ToolResult | None:
        """Page scripts can click, submit and send anything: asked once per site."""
        host = urlsplit(tab.url).hostname or tab.url
        if host in self._js_allowed:
            return None
        request = ApprovalRequest(
            tool=self.name,
            summary=f"run JavaScript on {host}",
            rule="browser-js",
            reason="a script acts on the site as the user, past the payment check",
        )
        if await ctx.approve(request):
            self._js_allowed.add(host)
            return None
        return ToolResult(
            f"Not done: running JavaScript on {host} needs the user's permission. Use "
            "snapshot, click and type instead, or ask the user.",
            is_error=True,
            meta={"blocked_rule": request.rule},
        )

    async def _payment_gate(
        self,
        tab: Tab,
        what: str,
        action: str,
        ctx: ToolContext,
        frames: set[str] | None = None,
    ) -> ToolResult | None:
        """A click that may spend money is the user's decision: ask first. ``frames``: the
        frames already allowed for this text, so that not every space in it asks."""
        if not what:
            with contextlib.suppress(BrowserError):
                what = await self.chrome.call(tab, _FOCUSED) or ""
        if not _PAYMENT.search(what) and (
            action == "submit the form" or action.startswith("press ")
        ):
            # Enter in a field presses its form's submit button: that button counts.
            with contextlib.suppress(BrowserError):
                submitter = await self.chrome.call(tab, _SUBMITTER) or ""
                if _PAYMENT.search(submitter):
                    what = submitter
        closed = what.startswith("frame ") and not action.startswith("click ")
        if closed and frames is not None:
            if what in frames:
                return None
            frames.add(what)
        if not _PAYMENT.search(what) and not closed:  # another site's frame: nobody can tell
            return None
        host = urlsplit(tab.url).hostname or tab.url
        hit = "" if what in action else f" ({what[:120]})"
        request = ApprovalRequest(
            tool=self.name,
            summary=f"{action}{hit} on {host}",
            rule="browser-payment",
            reason="it may spend money or commit to a purchase or subscription",
        )
        if await ctx.approve(request):
            return None
        return ToolResult(
            f"Not done: {action} on {host} may spend money or commit to a purchase. Ask the "
            "user to confirm it (or to do it themselves: action=show).",
            is_error=True,
            meta={"blocked_rule": request.rule},
        )

    # -- results ---------------------------------------------------------------------

    async def _page(
        self,
        tab: Tab,
        said: str,
        *,
        full_page: bool = False,
        find: str = "",
        full: bool = False,
    ) -> ToolResult:
        """``said`` plus the page: whole when asked, after a navigation or when most of it
        changed; otherwise only the lines that changed since the last time."""
        chrome = self.chrome
        if chrome.new_tabs:
            opened = [t for t in chrome.new_tabs if t in chrome.pages]
            chrome.new_tabs.clear()
            if opened:
                tab = await chrome.switch(opened[-1])
                await chrome.settle(tab, budget=8.0)
                said += " A new tab opened; it is the current tab now."
                full_page = True
        if tab.dialog is not None:
            return ToolResult(
                f"{said} The page opened a {tab.dialog['type']} dialog: "
                f"{tab.dialog['message']!r}. Answer with action=dialog accept=true|false.".strip()
            )
        options = {"max": FULL_CHARS if full else SNAPSHOT_CHARS, "find": find or None}
        page = await chrome.call(tab, f"window.__karox.snapshot({json.dumps(options)})")
        lines: list[str] = page["lines"]
        if tab.frames and any("] frame " in line for line in lines):
            lines = await chrome.with_frames(tab, lines, {**options, "find": None})
        header = _header(chrome, tab, page)
        previous = tab.lines
        tab.url = page["url"]
        if not find:
            tab.lines = lines
        navigated = tab.navigated
        tab.navigated = False
        body: str
        if find or full_page or full or navigated or previous is None:
            body = _whole(lines, page, find)
        else:
            diff = _diff(previous, lines)
            whole = _whole(lines, page, find)
            if not diff:
                body = "No change on the page."
            elif len("\n".join(diff)) > DIFF_SHARE * len(whole):
                body = whole
            else:
                body = "Changed on the page (- gone, + new, ~ changed):\n" + "\n".join(diff)
            if header == tab.header:
                header = ""  # same page and title: said before
        if header:
            tab.header = header
        parts = [p for p in (said, header, body) if p]
        return ToolResult("\n".join(parts) + self._extras(tab))

    def _extras(self, tab: Tab) -> str:
        chrome = self.chrome
        notes = chrome.notes + tab.notes
        chrome.notes.clear()
        tab.notes.clear()
        new = tab.console_total - self._console_seen.get(tab.target_id, 0)
        fresh = list(tab.console)[-new:] if new else []
        self._console_seen[tab.target_id] = tab.console_total
        errors = [line for line in fresh if not line.startswith("warning:")]
        if errors:
            shown = errors[-5:]
            more = f" (+{len(errors) - 5} more: action=console)" if len(errors) > 5 else ""
            notes.append("page errors: " + " | ".join(shown) + more)
        return "".join(f"\n[{note}]" for note in notes)

    def _tab_list(self) -> str:
        chrome = self.chrome
        rows = []
        for number, (target, info) in enumerate(chrome.pages.items(), 1):
            mark = "*" if target == chrome.current else " "
            rows.append(f"{mark}{number}. {info.title[:60] or '(no title)'} - {info.url[:100]}")
        return "Tabs (* = current):\n" + "\n".join(rows) if rows else "No tabs."


def _header(chrome: Chrome, tab: Tab, page: dict[str, Any]) -> str:
    count = len(chrome.pages)
    where = ""
    if count > 1:
        targets = list(chrome.pages)
        number = targets.index(tab.target_id) + 1 if tab.target_id in targets else "?"
        where = f" [tab {number}/{count}]"
    return f"Page: {page['title'][:100] or '(no title)'} - {page['url'][:200]}{where}"


def _whole(lines: list[str], page: dict[str, Any], find: str) -> str:
    if find:
        if not lines:
            return f"No line contains {find!r}."
        more = (
            f"\n({page['matches'] - len(lines)} more matches)"
            if page.get("matches", 0) > len(lines)
            else ""
        )
        return "\n".join(lines) + more
    text = "\n".join(lines) if lines else "(the page shows no text)"
    above, below = page.get("above", 0), page.get("below", 0)
    if above or below:
        text = (
            (f"({above} lines above)\n" if above else "")
            + text
            + (f"\n({below} lines below: scroll, snapshot find=..., or full=true)" if below else "")
        )
    return text


def _diff(old: list[str], new: list[str]) -> list[str]:
    """Changed lines; a line that only changed a little (a value, a state) is shown once,
    as it is now, with ``~``."""
    out: list[str] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(a=old, b=new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        gone, came = old[i1:i2], new[j1:j2]
        while gone and came and difflib.SequenceMatcher(a=gone[0], b=came[0]).ratio() >= 0.6:
            out.append(f"~ {came.pop(0)}")
            gone.pop(0)
        out += [f"- {line}" for line in gone]
        out += [f"+ {line}" for line in came]
    return out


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


_PLACES = {"top": (0.5, 0.0), "bottom": (0.5, 1.0), "left": (0.0, 0.5), "right": (1.0, 0.5)}


def _int(args: dict[str, Any], key: str, default: int) -> int:
    value = args.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else default


# Nothing focused is the body: its text is the whole page, not what a key acts on.
_FOCUSED = """(() => {
  let el = document.activeElement;
  while (el && el.contentDocument) el = el.contentDocument.activeElement;
  if (el && el.tagName === 'IFRAME') return 'frame ' + el.src;
  if (el && el === el.ownerDocument.body) return '';
  return el && el !== document.body && el !== document.documentElement
    ? window.__karox.describe(el) : '';
})()"""

_SUBMITTER = """(() => {
  let el = document.activeElement;
  while (el && el.contentDocument) el = el.contentDocument.activeElement;
  const form = el && el.form;
  if (!form) return '';
  const button = form.querySelector(
    'button:not([type]), button[type=submit], input[type=submit], input[type=image]');
  return button ? window.__karox.describe(button) : '';
})()"""


def _meant(args: dict[str, Any]) -> dict[str, Any]:
    """``args`` with the names this tool uses, where another name has a plain meaning."""
    out = {k: v for k, v in args.items() if k not in _MEANT_ARGS}
    for name, value in args.items():
        if name in _MEANT_ARGS:
            out.setdefault(_MEANT_ARGS[name], value)
    if (action := args.get("action")) in _MEANT_ACTIONS:
        out["action"] = _MEANT_ACTIONS[action]
    return out


def _same_page(one: str, other: str) -> bool:
    """Whether two addresses are the same page, whatever the place on it."""
    return unquote(one.partition("#")[0]) == unquote(other.partition("#")[0])


def _changed_at(path: str) -> int:
    """When a file was last written (0: it cannot be read now)."""
    try:
        return os.stat(path).st_mtime_ns
    except (OSError, ValueError):
        return 0


def _address(wanted: Any, ctx: ToolContext) -> str | ToolResult:
    """The full address of ``url=``: a web address, a local server or a file."""
    raw = str(wanted or "").strip()
    if not raw:
        return _error("url= is missing")
    url = raw
    # Two letters at least: "C:" starts a Windows path, not a scheme. Digits after the
    # colon are a port: localhost:3000.
    scheme = re.match(r"^([a-z][a-z0-9+.-]+):(?!\d+(?:[/?#]|$))", raw, re.IGNORECASE)
    if scheme and scheme.group(1).lower() == "file":
        parts = urlsplit(raw)
        if parts.netloc not in ("", "localhost"):
            # \\host\share: another computer, which also gets the user's login
            return _error("open takes files on this computer, not on a network share")
        # outside the allowed root: refused like read
        url = ctx.resolve(url2pathname(parts.path)).resolve().as_uri()
        url += re.sub(r"^[^?#]*", "", raw)
    elif scheme and scheme.group(1).lower() not in ("http", "https", "about"):
        return _error(f"open takes http(s) addresses and files, not {scheme.group(1)}:")
    if not scheme:
        path = ctx.resolve(raw.split("#")[0].split("?")[0])
        if path.is_file():
            url = path.resolve().as_uri() + raw[len(raw.split("#")[0].split("?")[0]) :]
        else:
            url = ("http://" if _local_host(raw) else "https://") + raw
    return url


def _count_tests(source: str) -> int:
    return len(re.findall(r"\b(?:test|it)(?:\.only)?\(", source))


def _on_this_computer(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme in ("file", "about"):
        return True
    host = parts.hostname or ""
    return host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost")


def _local_allowed(url: str, ctx: ToolContext) -> bool:
    """Not a local file, or one inside what this session may read."""
    parts = urlsplit(url)
    if parts.scheme.lower() != "file":
        return True
    if parts.netloc not in ("", "localhost"):
        return False
    try:
        ctx.resolve(url2pathname(parts.path))
    except Exception:  # outside the allowed root
        return False
    return True


def _local_host(address: str) -> bool:
    """An address without a scheme names a development server: localhost or an IP number."""
    host = urlsplit(f"//{address}").hostname or ""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _error(text: str) -> ToolResult:
    return ToolResult(f"Error: {text}", is_error=True)
