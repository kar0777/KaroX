# ruff: noqa: E501  (JavaScript)
"""Runs a file of tests against a page: the model writes them once in Playwright's words
(``test``, ``expect``, ``page``), KaroX runs them again after every change of the page.

The file's JavaScript runs in a tab of its own (the driver), so a page that reloads or
hangs does not take the tests with it. Whatever a test asks of the page comes here through
a binding and is done with real mouse and key events. Every test gets a freshly opened page
in a browser context of its own: empty storage, nothing left over from the test before.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import posixpath
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import url2pathname

from karox6.browser.cdp import BrowserError, CDPError
from karox6.browser.chrome import WINDOW, Chrome, Tab, _drag_event, key_events

TEST_LIMIT_S = 20.0  # one test
RUN_LIMIT_S = 100.0  # no new test starts after this
HANDS = 3  # tests at a time
MAX_FAILURES = 25  # listed
MAX_LOGS = 30
LINE_CHARS = 400  # of one failure
_BINDING = "__karoxCall"
# The first lines of a Playwright file: test, expect, page, fs, path and url are already there.
_MODULE = r"""(?:@?playwright[^"'\n]*|(?:node:)?(?:fs(?:/promises)?|path|url|process))["'][^\n]*$"""
_IMPORTS = re.compile(
    rf"""^[ \t]*(?:import\b[^\n"']*|(?:const|let|var)\b[^\n=]*=\s*require\()["']{_MODULE}""",
    re.MULTILINE,
)


@dataclass
class Report:
    passed: int = 0
    failures: list[str] = field(default_factory=list)
    left: list[str] = field(default_factory=list)  # not run: the time was up
    skipped: int = 0
    logs: list[str] = field(default_factory=list)  # console.log of the tests
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.passed > 0 and not self.failures and not self.left

    def text(self) -> str:
        total = self.passed + len(self.failures) + len(self.left)
        lines = [f"{self.passed} of {total} page tests passed ({self.seconds:.1f} s)."]
        if self.skipped:
            lines[0] += f" {self.skipped} skipped."
        lines += [f"FAILED {line}" for line in self.failures[:MAX_FAILURES]]
        if len(self.failures) > MAX_FAILURES:
            lines.append(f"... and {len(self.failures) - MAX_FAILURES} more failures")
        if self.left:
            names = ", ".join(json.dumps(name, ensure_ascii=False) for name in self.left[:10])
            lines.append(f"NOT RUN, the {RUN_LIMIT_S:.0f} s were up: {names}")
        lines += self.logs[:MAX_LOGS]
        return "\n".join(lines)


class PageTests:
    """One run of ``source`` against ``url``. ``allowed`` says which addresses a test may
    be on: a test acts without asking, so it stays on the page that is being built."""

    def __init__(self, chrome: Chrome, url: str, source: str, allowed: Callable[[str], bool]):
        self.chrome = chrome
        self.url = url
        self.source = _IMPORTS.sub("", source).replace("import.meta.url", "__fileURL")
        self.allowed = allowed
        self.downloads = Path(tempfile.mkdtemp(prefix="karox-tests-"))

    async def run(self) -> Report:
        chrome = self.chrome
        notes = len(chrome.notes)
        await chrome.tab()  # starts the browser
        before = chrome.current
        started = time.monotonic()
        report = Report()
        hands = [_Hand(self, report.logs) for _ in range(HANDS)]
        try:
            names = await hands[0].load()
            await hands[0].opens()
            errors: dict[int, str | None] = {}  # None: not run, the time was up
            todo = iter([n for n, (_, skip) in enumerate(names) if not skip])

            async def work(hand: _Hand) -> None:
                for number in todo:
                    late = time.monotonic() - started > RUN_LIMIT_S
                    errors[number] = None if late else await hand.one(number)

            busy = hands[: max(1, min(HANDS, len(names) // 2))]
            done = [asyncio.ensure_future(work(hand)) for hand in busy]
            try:
                await asyncio.gather(*done)
            finally:
                for task in done:
                    task.cancel()
                await asyncio.gather(*done, return_exceptions=True)
        finally:
            for hand in hands:
                await hand.close()
            chrome.new_tabs.clear()
            del chrome.notes[notes:]  # the tests' downloads are not the user's
            await asyncio.to_thread(shutil.rmtree, self.downloads, True)
            chrome.current = before if before in chrome.pages else None
        for number, (name, skip) in enumerate(names):
            error = errors.get(number)
            if skip:
                report.skipped += 1
            elif error is None:
                report.left.append(name)
            elif error:
                line = f"{json.dumps(name, ensure_ascii=False)}: {error}"
                report.failures.append(line[:LINE_CHARS] + ("..." if line[LINE_CHARS:] else ""))
            else:
                report.passed += 1
        report.seconds = time.monotonic() - started
        return report


class _Hand:
    """Does one test after the other: a driver tab and the page of the current test."""

    def __init__(self, run: PageTests, logs: list[str]) -> None:
        self.logs = logs
        self.chrome = run.chrome
        self.url = run.url
        self.source = run.source
        self.allowed = run.allowed
        self.driver: Tab | None = None
        self.page: Tab | None = None
        self.context = ""
        self.at = (0.0, 0.0)  # where the mouse is
        self.window = WINDOW
        self.held: dict[str, Any] = {}  # the button it holds down
        self.modifiers = 0  # held keys: Shift, Control, Alt, Meta
        self.over = False  # a native drag has entered the page
        self.downloads = run.downloads / str(id(self))
        self.taken: set[str] = set()  # downloads a test has been given

    async def close(self) -> None:
        await self._close_page()
        await self._close_driver()

    # -- the two tabs ------------------------------------------------------------------

    async def load(self) -> list[tuple[str, bool]]:
        """A driver tab with the file in it; the names of its tests."""
        chrome = self.chrome
        self.driver = driver = await chrome.new_tab("about:blank")
        chrome.bindings[driver.session] = self._called
        await chrome.send(driver, "Runtime.addBinding", {"name": _BINDING})
        await self._drive(DRIVER_JS)
        folder = url2pathname(posixpath.dirname(urlsplit(self.url).path)).replace("\\", "/")
        await self._drive(f"__karoxFolder({json.dumps(folder)})")
        # one line before the file: V8 counts from 1
        await self._drive(f"{self.source}\n//# sourceURL=tests.js", repl=True)
        names = await self._drive("__karoxTests()")
        if not names:
            raise BrowserError(
                "the file has no test(...): write test('name', async ({page}) => {...})"
            )
        return [(str(name), bool(skip)) for name, skip in names]

    async def _drive(self, expression: str, *, repl: bool = False, timeout: float = 10.0) -> Any:
        assert self.driver is not None
        params = {"expression": expression, "awaitPromise": True, "returnByValue": True}
        if repl:
            params["replMode"] = True
        reply = await self.chrome.send(self.driver, "Runtime.evaluate", params, timeout=timeout)
        if details := reply.get("exceptionDetails"):
            thrown = (details.get("exception") or {}).get("description") or details.get("text")
            line = details.get("lineNumber", 0) + 1
            raise BrowserError(f"the test file: line {line}: {str(thrown).splitlines()[0][:300]}")
        return (reply.get("result") or {}).get("value")

    async def _close_driver(self) -> None:
        if self.driver is not None:
            self.chrome.bindings.pop(self.driver.session, None)
            with contextlib.suppress(BrowserError):
                await self.chrome.close_tab(self.driver.target_id)
            self.driver = None

    async def _open_page(self) -> None:
        chrome = self.chrome
        assert chrome.cdp is not None
        made = await chrome.cdp.send("Target.createBrowserContext", {"disposeOnDetach": True})
        self.context = made["browserContextId"]
        self.page = await chrome.new_tab("about:blank", context=self.context)
        self.downloads.mkdir(parents=True, exist_ok=True)
        save = {"behavior": "allowAndName", "downloadPath": str(self.downloads)}
        params = {**save, "browserContextId": self.context, "eventsEnabled": True}
        await chrome.cdp.send("Browser.setDownloadBehavior", params)
        self.at, self.held, self.modifiers, self.over = (0.0, 0.0), {}, 0, False
        # it behaves as the window in front, though other tests run beside it
        await chrome.send(self.page, "Emulation.setFocusEmulationEnabled", {"enabled": True})
        await chrome.send(self.page, "Input.setInterceptDrags", {"enabled": True})
        await self._size(*WINDOW)
        await self._media({"prefers-color-scheme": "light"}, "")  # not the user's setting
        await self._loaded(self.page, "Page.navigate", {"url": self.url})

    async def _goto(self, page: Tab, wanted: str, untouched: bool, first: bool) -> None:
        """``page.goto``. The page is open already: a test's first address with another #part
        is opened anew, as in a new window; a later one only changes the #part."""
        target = self._target(wanted)
        if untouched and target == self.url:
            return
        if first and target.partition("#")[0] == page.url.partition("#")[0]:
            await self._loaded(page, "Page.navigate", {"url": "about:blank"})
        await self._loaded(page, "Page.navigate", {"url": target})

    def _target(self, wanted: str) -> str:
        """The address a test means: short ones belong to the page, and a server it made up
        (http://localhost:3000/) is the page, too, when that is a file."""
        there = asked = urlsplit(urljoin(self.url, wanted))
        here = urlsplit(self.url)
        if here.scheme == "file":
            name = posixpath.basename(there.path)
            found = Path(url2pathname(there.path)).is_file()
            if there.scheme != "file":
                if not self.allowed(there.geturl()):
                    raise BrowserError(f"{wanted[:120]}: tests stay on local pages")
                there = here
            elif there.netloc or not name or (name == posixpath.basename(here.path) and not found):
                there = here
            elif not found:
                raise BrowserError(f"{wanted[:120]}: there is no such file")
        target = urlunsplit((*there[:3], asked.query, asked.fragment))
        if not self.allowed(target):
            raise BrowserError(f"{wanted[:120]}: tests stay on local pages")
        return target

    async def _loaded(self, page: Tab, method: str, params: dict[str, Any] | None = None) -> None:
        """Open or reload, until the load event is over (``expect`` waits for the rest)."""
        page.navigated = False
        reply = await self.chrome.send(page, method, params)
        if reply.get("errorText"):
            address = (params or {}).get("url", self.url)
            raise BrowserError(f"could not open {address}: {reply['errorText']}")
        if method == "Page.navigate" and not reply.get("loaderId"):  # only the #part changed
            await self._drawn(page)
            return
        end = time.monotonic() + 15.0
        while time.monotonic() < end:
            if page.dialog is not None:
                return
            if page.navigated:
                with contextlib.suppress(BrowserError):  # between two documents
                    if (
                        await self.chrome.call(page, "document.readyState", timeout=2.0)
                        == "complete"
                    ):
                        break
            await asyncio.sleep(0.02)
        await self._drawn(page)

    async def _close_page(self) -> None:
        self.page = None
        if self.context and self.chrome.cdp is not None:
            with contextlib.suppress(BrowserError):
                await self.chrome.cdp.send(
                    "Target.disposeBrowserContext", {"browserContextId": self.context}
                )
        self.context = ""
        self.taken |= {file.name for file in self.downloads.glob("*")}  # not the next test's

    async def opens(self) -> None:
        """A page that breaks as it opens fails every test, slowly: say it once."""
        try:
            await self._open_page()
            assert self.page is not None
            thrown = [line for line in self.page.console if line.startswith("uncaught")]
            if thrown:
                raise BrowserError(f"no test was run, the page breaks as it opens: {thrown[0]}")
        finally:
            await self._close_page()

    async def one(self, number: int) -> str:
        """Run one test; why it failed, or an empty string."""
        try:
            if self.driver is None:
                await self.load()
            await self._open_page()
            page = self.page
            assert page is not None
            run = f"__karoxRun({number}, {json.dumps(self.url)})"
            error, logs = await self._drive(run, timeout=TEST_LIMIT_S)
            self.logs += logs
            thrown = [line for line in page.console if line.startswith("uncaught")]
            if thrown and error:
                error += f" [page: {thrown[-1]}]"
            return error or (f"the page threw an error: {thrown[0]}" if thrown else "")
        except CDPError as exc:
            if not self.chrome.running or "got no answer" not in str(exc):
                raise
            # the test or the page hangs: both tabs are replaced, the next test starts clean
            await self._close_driver()
            await self.load()
            return f"did not end within {TEST_LIMIT_S:.0f} s"
        finally:
            await self._close_page()

    # -- what a test asks of the page ----------------------------------------------------

    def _called(self, payload: str) -> None:
        self.chrome.spawn(self._answer(json.loads(payload)))

    async def _answer(self, asked: dict[str, Any]) -> None:
        error, value = "", None
        page = self.page
        work: asyncio.Future[Any] | None = None
        try:
            if page is None:
                raise BrowserError("the test is over")
            work = asyncio.ensure_future(self._do(page, str(asked["op"]), asked["args"]))
            while not work.done() or page.dialog is not None:
                if page.dialog is not None:
                    await self._dialog(page)
                await asyncio.wait({work}, timeout=0.03)
            value = work.result()
            if not self.allowed(page.url):
                raise BrowserError(f"the page went to {page.url[:120]}: tests stay on local pages")
        except (BrowserError, LookupError, TypeError, ValueError) as exc:
            if work is not None:
                work.cancel()
            error, value = (str(exc) or type(exc).__name__).splitlines()[0], None
        said = ", ".join(
            json.dumps(part, ensure_ascii=False)
            for part in (asked["id"], error, value, page.url if page else "")
        )
        with contextlib.suppress(BrowserError):
            if self.driver is not None:
                await self._drive(f"void __karoxAnswer({said})")

    async def _dialog(self, page: Tab) -> None:
        """alert, confirm, prompt: the test's page.on('dialog') decides, else dismissed."""
        about = page.dialog or {}
        answer = await self._drive(f"__karoxDialog({json.dumps(about, default=str)})") or {}
        await self.chrome.answer_dialog(
            page, accept=bool(answer.get("accept")), text=str(answer.get("text") or "")
        )

    async def _do(self, page: Tab, op: str, args: list[Any]) -> Any:
        chrome = self.chrome
        if op == "evaluate":
            params = {"expression": args[0], "awaitPromise": True, "returnByValue": True}
            reply = await chrome.send(page, "Runtime.evaluate", params, timeout=TEST_LIMIT_S)
            if details := reply.get("exceptionDetails"):
                thrown = (details.get("exception") or {}).get("description") or details.get("text")
                raise BrowserError(f"in the page: {str(thrown).splitlines()[0][:300]}")
            result = reply.get("result") or {}
            if number := result.get("unserializableValue"):  # NaN, Infinity
                return {"karoxNumber": number}
            if result.get("type") == "undefined":
                return {"karoxUndefined": True}
            return result.get("value")
        if op == "look":  # what a locator finds
            return await self._look(page, args[0], str(args[1]), args[2])
        if op == "point":  # where to click it
            return await self._point(page, args[0], args[1])
        if op == "mouse":
            await self._mouse(page, *args)
        elif op == "wheel":
            await chrome.mouse(page, "mouseWheel", *self.at, deltaX=args[0], deltaY=args[1])
        elif op == "drag":
            await chrome.drag(page, (args[0], args[1]), (args[2], args[3]))
            await chrome.send(page, "Input.setInterceptDrags", {"enabled": True})
            self.at = (args[2], args[3])
        elif op == "press":
            mods = [name for name, bit in MODIFIERS.items() if self.modifiers & bit]
            for event in key_events("+".join([*mods, str(args[0])])):
                await chrome.send(page, "Input.dispatchKeyEvent", event)
        elif op == "hold":
            await self._hold(page, str(args[0]), bool(args[1]))
        elif op == "download":
            return await self._download()
        elif op == "init":
            await chrome.send(page, "Page.addScriptToEvaluateOnNewDocument", {"source": args[0]})
            return None
        elif op == "type":
            for char in str(args[0]).replace("\r\n", "\n"):
                await chrome.type_key(page, char)
        elif op == "insert":
            if args[0]:
                await chrome.send(page, "Input.insertText", {"text": str(args[0])})
            else:
                await chrome.key(page, "Delete")
        elif op == "size":
            await self._size(int(args[0]), int(args[1]))
        elif op == "media":
            await self._media(args[0], args[1] or "")
        elif op == "reload":
            await self._loaded(page, "Page.reload")
            return None
        elif op == "goto":
            await self._goto(page, str(args[0] or ""), bool(args[1]), bool(args[2]))
            return None
        elif op == "where":  # its answer brings the page's address
            return None
        else:
            raise BrowserError(f"no such call: {op}")
        await self._drawn(page)
        return None

    async def _download(self) -> dict[str, str]:
        """The next file the page downloads: its name and text."""
        end = time.monotonic() + 5.0
        while time.monotonic() < end:
            for file in self.downloads.glob("*"):
                name = self.chrome.download_names.get(file.name)  # none: not complete yet
                if name and file.name not in self.taken and file.suffix != ".crdownload":
                    self.taken.add(file.name)
                    return {"name": name, "text": file.read_text("utf-8", "replace")[:1_000_000]}
            await asyncio.sleep(0.05)
        raise BrowserError("the page downloaded nothing")

    async def _drawn(self, page: Tab) -> None:
        """Two frames: what the page does at once in answer to an event is on it."""
        if page.dialog is None:
            with contextlib.suppress(BrowserError):  # the page may be on its way to another
                await self.chrome.call(page, _TWO_FRAMES, timeout=2.0)

    async def _size(self, width: int, height: int) -> None:
        assert self.page is not None
        self.window = (width, height)
        size = {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": False}
        await self.chrome.send(self.page, "Emulation.setDeviceMetricsOverride", size)

    async def _media(self, features: dict[str, str], media: str) -> None:
        assert self.page is not None
        wanted = [{"name": name, "value": value} for name, value in features.items()]
        params = {"media": media, "features": wanted}
        await self.chrome.send(self.page, "Emulation.setEmulatedMedia", params)

    async def _look(self, page: Tab, chain: list[Any], what: str, arg: Any) -> Any:
        parts = ", ".join(json.dumps(part) for part in (chain, what, arg))
        return await self.chrome.call(page, f"({LOCATE_JS})({parts})")

    async def _point(self, page: Tab, chain: list[Any], at: Any) -> list[float]:
        """The point of the element a mouse reaches, once it stands still."""
        end = time.monotonic() + 2.0
        last: Any = None
        while True:
            spot = await self._look(page, chain, "point", at)
            if "x" in spot and last == spot:
                return [spot["x"], spot["y"]]
            if time.monotonic() > end and (last == spot or "x" not in spot):
                raise BrowserError(spot.get("error") or "the element does not stand still")
            last = spot
            await asyncio.sleep(0.03)

    async def _hold(self, page: Tab, key: str, down: bool) -> None:
        bit = MODIFIERS.get(key, 0)
        if bit:
            self.modifiers = self.modifiers | bit if down else self.modifiers & ~bit
            event: dict[str, Any] = {"key": key, "code": f"{key}Left"}
        else:
            event = dict(key_events(key)[0 if down else 1])
        event |= {"type": event.get("type", "rawKeyDown") if down else "keyUp"}
        event["modifiers"] = self.modifiers
        await self.chrome.send(page, "Input.dispatchKeyEvent", event)

    async def _mouse(self, page: Tab, kind: str, *how: Any) -> None:
        x, y, button, count = how
        chrome = self.chrome
        if kind == "move":
            width, height = self.window
            if (x >= width or y >= height) and not self.held and page.dragged is None:
                raise BrowserError(
                    f"{x:.0f}, {y:.0f} is outside the window of {width} x {height}: scroll there "
                    "first (locator.scrollIntoViewIfNeeded) or set a larger viewport"
                )
            start = self.at
            steps = max(int(count), 1)
            for number in range(1, steps + 1):
                part = number / steps
                self.at = (start[0] + (x - start[0]) * part, start[1] + (y - start[1]) * part)
                if page.dragged is not None:  # the browser's own drag and drop
                    for step in ("dragOver",) if self.over else ("dragEnter", "dragOver"):
                        await self._dragged(page, step)
                    self.over = True
                    continue
                extra = {**self.held, "modifiers": self.modifiers}
                await chrome.mouse(page, "mouseMoved", *self.at, **extra)
            return
        if kind == "Released" and page.dragged is not None:
            await self._dragged(page, "drop")
            page.dragged, self.over, self.held = None, False, {}
            return
        event = {"type": f"mouse{kind}", "button": button, "clickCount": int(count)}
        self.held = (
            {"button": button, "buttons": _BUTTONS.get(button, 1)} if kind == "Pressed" else {}
        )
        if self.held:
            event["buttons"] = self.held["buttons"]
        event |= {"x": self.at[0], "y": self.at[1], "modifiers": self.modifiers}
        # its answer comes only when a dialog it opens is closed: _answer does that
        await chrome.send(page, "Input.dispatchMouseEvent", event)

    async def _dragged(self, page: Tab, kind: str) -> None:
        event = _drag_event(kind, self.at, page)
        await self.chrome.send(page, "Input.dispatchDragEvent", event)


_BUTTONS = {"left": 1, "right": 2, "middle": 4}
MODIFIERS = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}
_TWO_FRAMES = (
    "new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(1))))"
)

# In the page, KaroX's world: what a locator (a chain of steps) finds, and its state.
LOCATE_JS = r"""(chain, what, arg) => {
  const squash = t => (t || '').replace(/\s+/g, ' ').trim();
  const textOf = el => squash(el.innerText === undefined ? el.textContent : el.innerText);
  const says = (text, want, exact) => {
    if (want && want.re !== undefined) return new RegExp(want.re, want.flags).test(text);
    want = squash(String(want));
    return exact ? text === want : text.toLowerCase().includes(want.toLowerCase());
  };
  const shown = el => { const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden' && (!el.checkVisibility || el.checkVisibility()); };
  const once = list => [...new Set(list)];
  const inner = list => list.filter(el => !list.some(other => other !== el && el.contains(other)));
  const byText = (root, want, exact) => inner([...root.querySelectorAll('*')].filter(el =>
    !/^(SCRIPT|STYLE|HEAD|TITLE|NOSCRIPT)$/.test(el.tagName) && (says(textOf(el), want, exact) ||
    (el.tagName === 'INPUT' && /^(button|submit|reset)$/.test(el.type) && says(squash(el.value), want, exact)))));
  const all = (root, css) => {
    css = css.trim().replace(/^css=/, '');
    let m;
    if (css.includes('>>')) return css.split('>>').reduce((found, part) => once(found.flatMap(el => all(el, part))), [root]);
    if ((m = /^text=(["']?)(.*)\1$/.exec(css))) return byText(root, m[2], !!m[1]);
    // Playwright's additions to CSS: :has-text("x"), :text("x"), :text-is("x"), :visible
    if ((m = /^(.*?):(has-text|text-is|text|visible)(?:\(\s*(["'])(.*?)\3\s*\))?(?![\w-])(.*)$/.exec(css))) {
      let found = all(root, /(^|[\s>+~])$/.test(m[1]) ? m[1] + '*' : m[1]);
      if (m[2] === 'visible') found = found.filter(shown);
      else { found = found.filter(el => says(textOf(el), m[4], m[2] === 'text-is')); if (m[2] !== 'has-text') found = inner(found); }
      const rest = m[5];
      if (!rest.trim()) return found;
      if (/^[\s>+~]/.test(rest)) return once(found.flatMap(el => all(el, ':scope' + rest)));
      return found.filter(el => all(el.parentNode, '*' + rest).includes(el));
    }
    return [...root.querySelectorAll(css)];
  };
  const NATIVE = { button: 'button, input[type=button], input[type=submit], input[type=reset], summary', link: 'a[href]',
    checkbox: 'input[type=checkbox]', radio: 'input[type=radio]', combobox: 'select', option: 'option', listitem: 'li', list: 'ul, ol',
    textbox: 'input:not([type]), input[type=text], input[type=email], input[type=tel], input[type=url], textarea, [contenteditable=true]',
    spinbutton: 'input[type=number]', searchbox: 'input[type=search]', slider: 'input[type=range]', heading: 'h1, h2, h3, h4, h5, h6',
    table: 'table', row: 'tr', cell: 'td', columnheader: 'th', dialog: 'dialog', img: 'img', navigation: 'nav', main: 'main' };
  const nameOf = el => squash(el.getAttribute('aria-label')) ||
    squash((el.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => { const n = id && document.getElementById(id); return n ? n.textContent : ''; }).join(' ')) ||
    (el.labels && el.labels.length ? squash(el.labels[0].innerText) : '') || squash(el.innerText) ||
    squash(el.getAttribute('alt') || (/^(button|submit|reset)$/.test(el.type) ? el.value : '') || el.getAttribute('title') || el.getAttribute('placeholder'));
  let found = [document];
  for (const step of chain) {
    if (step.css !== undefined) found = once(found.flatMap(el => all(el, step.css)));
    else if (step.text !== undefined) found = once(found.flatMap(el => byText(el, step.text, step.exact)));
    else if (step.has !== undefined) found = found.filter(el => says(textOf(el), step.has));
    else if (step.hasNot !== undefined) found = found.filter(el => !says(textOf(el), step.hasNot));
    else if (step.nth !== undefined) found = found.slice(step.nth, step.nth === -1 ? undefined : step.nth + 1);
    else if (step.label !== undefined) found = once(found.flatMap(el => [...el.querySelectorAll('input, select, textarea, [aria-label], [aria-labelledby]')].filter(f => says(nameOf(f), step.label, step.exact))));
    else if (step.role !== undefined) {
      const css = `[role="${step.role}"]` + (NATIVE[step.role] ? ', ' + NATIVE[step.role] : '');
      found = once(found.flatMap(el => [...el.querySelectorAll(css)])).filter(el => shown(el) && (step.name === undefined || step.name === null || says(nameOf(el), step.name, step.exact)));
    }
  }
  if (what === 'count') return found.length;
  if (what === 'mark') { found.forEach((el, i) => el.setAttribute('data-karox-mark', i)); return found.length; }  // for the page's own scripts
  if (what === 'texts') return found.map(el => arg === 'inner' ? el.innerText : el.textContent);
  const el = found[0];
  if (what === 'state') {
    if (!el) return { count: 0 };
    return { count: found.length, visible: shown(el), text: textOf(el), value: 'value' in el ? String(el.value) : null,
      checked: el.type === 'checkbox' || el.type === 'radio' ? el.checked : el.getAttribute('aria-checked') === 'true' || el.getAttribute('aria-pressed') === 'true',
      disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true', focused: document.activeElement === el,
      attribute: arg && arg.attribute ? el.getAttribute(arg.attribute) : null, css: arg && arg.css ? getComputedStyle(el).getPropertyValue(arg.css) : null,
      classes: el.getAttribute('class') || '' };
  }
  if (!el) return { error: 'nothing on the page matches it' };
  if (what === 'innerText') return { value: el.innerText };
  if (what === 'textContent') return { value: el.textContent };
  if (what === 'innerHTML') return { value: el.innerHTML };
  if (what === 'attribute') return { value: el.getAttribute(arg) };
  if (what === 'box') { const r = el.getBoundingClientRect(); return { value: r.width || r.height ? { x: r.left, y: r.top, width: r.width, height: r.height } : null }; }
  if (what === 'view') { el.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' }); return {}; }
  if (what === 'focus') {
    el.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' });
    el.focus();
    if (document.activeElement !== el && !el.contains(document.activeElement)) return { error: 'it does not take the focus' };
    if (arg === 'all') { if (typeof el.select === 'function') { try { el.select(); } catch (e) {} } else getSelection().selectAllChildren(el); }
    const direct = el.tagName === 'INPUT' && /^(date|datetime-local|month|week|time|color|range)$/.test(el.type);
    if (arg !== null && typeof arg === 'object' && direct) {  // a field typing does not fill
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, arg.fill);
      el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true }));
      return { done: true };
    }
    if (arg !== null && typeof arg === 'object') { if (typeof el.select === 'function') el.select(); else getSelection().selectAllChildren(el); }
    return {};
  }
  if (what === 'choose') {
    if (el.tagName !== 'SELECT') return { error: 'it is not a <select>' };
    const want = arg && typeof arg === 'object' ? arg : { any: arg };
    const option = [...el.options].find((o, i) => want.index !== undefined ? i === want.index : want.value !== undefined ? o.value === want.value :
      want.label !== undefined ? squash(o.text) === squash(want.label) : o.value === String(want.any) || squash(o.text) === squash(String(want.any)));
    if (!option) return { error: 'it has no such option; it has ' + [...el.options].slice(0, 12).map(o => JSON.stringify(squash(o.text))).join(', ') };
    el.value = option.value;
    el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true }));
    return {};
  }
  if (what === 'point') {
    let seen = el, r = el.getBoundingClientRect();
    if ((r.width < 1 || r.height < 1) && el.labels && el.labels[0]) { seen = el.labels[0]; r = seen.getBoundingClientRect(); }
    if (r.top < 0 || r.left < 0 || r.bottom > innerHeight || r.right > innerWidth) {
      seen.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' }); r = seen.getBoundingClientRect(); }
    if (r.width < 1 || r.height < 1 || !shown(seen)) return { error: 'it is not visible' };
    const at = () => [r.left + (arg ? arg.x : r.width / 2), r.top + (arg ? arg.y : r.height / 2)];
    const label = hit => el.labels && [...el.labels].some(l => l.contains(hit));
    const free = hit => !hit || hit === seen || seen.contains(hit) || hit.contains(seen) || label(hit) || hit.shadowRoot;
    let [x, y] = at(), hit = document.elementFromPoint(x, y);
    if (!free(hit)) {  // under a header that stays in view: scroll it out from there
      seen.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' }); r = seen.getBoundingClientRect();
      [x, y] = at(); hit = document.elementFromPoint(x, y);
    }
    if (!hit) return { error: 'its place is outside the window' };
    if (!free(hit))
      return { error: 'it is covered by ' + window.__karox.describe(hit) };
    return { x, y };
  }
  return { error: 'unknown question ' + what };
}"""

# In the driver tab: test, expect and page, in Playwright's words.
DRIVER_JS = r"""(() => {
let logs = [];
for (const how of ['log', 'info', 'warn', 'error']) console[how] = (...parts) => { logs.push(parts.map(p => typeof p === 'string' ? p : show(p)).join(' ').slice(0, 600)); };
const files = new Map(), fs = { readFileSync: path => { if (!files.has(path)) throw new Error('tests read only what the page downloaded'); return files.get(path); } };
fs.promises = { readFile: async path => fs.readFileSync(path) }; fs.readFile = fs.promises.readFile;
let folder = '/';
const tidy = p => { const out = []; for (const part of p.split('/')) { if (part === '..') out.pop(); else if (part && part !== '.') out.push(part); } return (p[0] === '/' ? '/' : '') + out.join('/'); };
const path = { sep: '/', join: (...p) => tidy(p.filter(Boolean).join('/')), resolve: (...p) => tidy([folder, ...p].reduce((a, b) => /^(\/|[a-z]:)/i.test(b) ? b : a + '/' + b)),
  dirname: p => p.replace(/\/[^/]*$/, '') || '/', basename: (p, end = '') => { const b = p.replace(/.*\//, ''); return end && b.endsWith(end) ? b.slice(0, -end.length) : b; }, extname: p => (/[^/](\.[^./]*)$/.exec(p) || ['', ''])[1] };
const url = { URL, pathToFileURL: p => new URL('file://' + (p[0] === '/' ? '' : '/') + encodeURI(p).replace(/#/g, '%23').replace(/\?/g, '%3F')), fileURLToPath: u => decodeURIComponent(new URL(u).pathname).replace(/^\/(?=[a-z]:)/i, '') };
window.__karoxFolder = f => { folder = f; Object.assign(window, { __dirname: f, __filename: f + '/page.test.js', __fileURL: url.pathToFileURL(f + '/page.test.js').href }); };
const tests = [], before = [], after = [], scope = [], waiting = new Map();
let next = 0, handlers = [], loose = [], soft = [], fresh = true, went = false, failed = false, address = '';
const SHOWN = 5;  // failures of one test: after them it ends
const where = error => { const m = /tests\.js:(\d+)/.exec(error.stack || ''); return m ? 'line ' + m[1] + ': ' : ''; };
const show = v => { let s; if (typeof v === 'function') return 'a function: it is not called'; try { s = v instanceof RegExp ? String(v) : typeof v === 'number' || v === undefined ? String(v) : JSON.stringify(v); } catch (e) { s = String(v); }
  s = String(s); return s.length > 160 ? s.slice(0, 160) + '…' : s; };
// what a check waits for the page: 2 s, and little once the test has failed anyway
const patience = () => Date.now() + (failed ? 500 : 2000);
const sleep = ms => new Promise(done => setTimeout(done, ms));
const failure = (message, at) => { const e = new Error(message); e.stack = at.stack; return e; };
const pack = v => v instanceof RegExp ? { re: v.source, flags: v.flags.replace('g', '') } : v;

function call(op, ...args) {
  const at = new Error();
  fresh = false;
  return new Promise((ok, no) => {
    const id = ++next;
    waiting.set(id, { ok, no: message => no(failure(message, at)) });
    __karoxCall(JSON.stringify({ id, op, args: args.map(a => a === undefined ? null : a) }));
  });
}
window.__karoxAnswer = (id, error, value, at) => { address = at || address; const w = waiting.get(id); waiting.delete(id); if (w) error ? w.no(error) : w.ok(value); };
window.__karoxDialog = async about => {
  const answer = { accept: false, text: '' };
  let decided; const done = new Promise(ok => { decided = ok; });
  const dialog = { done, type: () => about.type, message: () => about.message, defaultValue: () => '',
    accept: async text => { answer.accept = true; answer.text = text || ''; decided(); }, dismiss: async () => { answer.accept = false; decided(); } };
  if (about.type === 'alert') answer.accept = true;
  for (const h of [...handlers]) { if (h.once) handlers = handlers.filter(o => o !== h); await h.fn(dialog); }
  return answer;
};

class Locator {
  constructor(chain, name) { this.chain = chain; this.name = name; }
  _with(step, name) { return new Locator([...this.chain, step], this.name + name); }
  locator(css, o) { const l = typeof css === 'string' ? this._with({ css }, ' ' + css) : new Locator([...this.chain, ...css.chain], this.name + ' ' + css.name); return o ? l.filter(o) : l; }
  nth(n) { return this._with({ nth: n }, `.nth(${n})`); }
  first() { return this.nth(0); }
  last() { return this.nth(-1); }
  filter(o) { let l = this; if (o.hasText !== undefined) l = l._with({ has: pack(o.hasText) }, ` with ${show(o.hasText)}`);
    if (o.hasNotText !== undefined) l = l._with({ hasNot: pack(o.hasNotText) }, ` without ${show(o.hasNotText)}`);
    if (o.has || o.hasNot) throw new Error('filter takes hasText and hasNotText here'); return l; }
  getByText(text, o = {}) { return this._with({ text: pack(text), exact: !!o.exact }, ` text ${show(text)}`); }
  getByRole(role, o = {}) { return this._with({ role, name: pack(o.name), exact: !!o.exact }, ` ${role}${o.name === undefined ? '' : ' ' + show(o.name)}`); }
  getByLabel(label, o = {}) { return this._with({ label: pack(label), exact: !!o.exact }, ` label ${show(label)}`); }
  getByPlaceholder(t) { return this.locator(`[placeholder*=${JSON.stringify(t)} i]`); }
  getByTitle(t) { return this.locator(`[title*=${JSON.stringify(t)} i]`); }
  getByTestId(t) { return this.locator(`[data-testid=${JSON.stringify(t)}]`); }
  _look(what, arg) { return call('look', this.chain, what, arg === undefined ? null : arg); }
  async _get(what, arg) {  // waits for the element, as Playwright does
    const at = new Error();
    for (const end = patience(); ;) {
      const r = await this._look(what, arg);
      if (!r.error) return r;
      if (Date.now() > end) throw failure(`${this.name.trim()}: ${r.error}`, at);
      await sleep(50);
    }
  }
  async _point(o) { try { return await call('point', this.chain, o && o.position || null); } catch (e) { e.message = `${this.name.trim()}: ${e.message}`; throw e; } }
  async click(o = {}) {
    const at = new Error(), p = await this._point(o).catch(e => { throw failure(e.message, at); });
    for (const key of o.modifiers || []) await call('hold', keyName(key), true);
    await page.mouse.click(p[0], p[1], o);
    for (const key of o.modifiers || []) await call('hold', keyName(key), false);
  }
  dblclick(o = {}) { return this.click({ ...o, clickCount: 2 }); }
  async hover(o) { const p = await this._point(o); await page.mouse.move(p[0], p[1]); }
  async dragTo(to, o = {}) {
    const a = await this._point({ position: o.sourcePosition }); let b = await to._point({ position: o.targetPosition });
    const again = await this._point({ position: o.sourcePosition });
    if (again[0] !== a[0] || again[1] !== a[1]) b = await to._point({ position: o.targetPosition });
    await call('drag', again[0], again[1], b[0], b[1]);
  }
  async fill(text) { const r = await this._get('focus', { fill: String(text) }); if (!r.done) await call('insert', String(text)); }
  clear() { return this.fill(''); }
  async type(text) { await this._get('focus'); await call('type', String(text)); }
  pressSequentially(text) { return this.type(text); }
  async press(key) { await this._get('focus'); await page.keyboard.press(key); }
  async focus() { await this._get('focus'); }
  async selectOption(v) { await this._get('choose', Array.isArray(v) ? v[0] : v); }
  async setChecked(on) { if (await this.isChecked() !== on) await this.click(); if (await this.isChecked() !== on) throw new Error(`${this.name.trim()}: still ${on ? 'un' : ''}checked after a click`); }
  check() { return this.setChecked(true); }
  uncheck() { return this.setChecked(false); }
  dispatchEvent(type, init = {}) { return this.evaluate((el, [type, init]) => { const Kind = /^(drag|drop)/.test(type) ? DragEvent : /^key/.test(type) ? KeyboardEvent : /^pointer/.test(type) ? PointerEvent : /^(mouse|click|dbl|context)/.test(type) ? MouseEvent : Event;
    el.dispatchEvent(new Kind(type, { bubbles: true, cancelable: true, ...(Kind === DragEvent ? { dataTransfer: new DataTransfer() } : {}), ...init })); }, [type, init]); }
  scrollIntoViewIfNeeded() { return this._get('view'); }
  count() { return this._look('count'); }
  async evaluate(fn, arg) { await this._get('innerText'); return this.first()._own(`found => (${fn})(found[0], ${JSON.stringify(arg)})`); }
  evaluateAll(fn, arg) { return this._own(`found => (${fn})(found, ${JSON.stringify(arg)})`); }
  async _own(run) {
    await this._look('mark');
    return page.evaluate(`(${run})((() => { const at = 'data-karox-mark', found = [...document.querySelectorAll('[' + at + ']')].sort((a, b) => a.getAttribute(at) - b.getAttribute(at));
      found.forEach(el => el.removeAttribute(at)); return found; })())`);
  }
  async all() { const n = await this.count(); return Array.from({ length: n }, (_, i) => this.nth(i)); }
  allTextContents() { return this._look('texts'); }
  allInnerTexts() { return this._look('texts', 'inner'); }
  async innerText() { return (await this._get('innerText')).value; }
  async textContent() { return (await this._get('textContent')).value; }
  async innerHTML() { return (await this._get('innerHTML')).value; }
  async getAttribute(name) { return (await this._get('attribute', name)).value; }
  async boundingBox() { return (await this._get('box')).value; }
  async state(arg) { return this._look('state', arg); }
  async _state() { await this._get('innerText'); return this.state(); }
  async inputValue() { return (await this._state()).value; }
  async isChecked() { return (await this._state()).checked; }
  async isDisabled() { return (await this._state()).disabled; }
  async isEnabled() { return !(await this._state()).disabled; }
  async isVisible() { return !!(await this.state()).visible; }
  async isHidden() { return !(await this.state()).visible; }
  async waitFor(o = {}) {
    const want = o.state || 'visible', at = new Error();
    for (const end = Date.now() + Math.min(o.timeout || 5000, 15000); ;) {
      const s = await this.state();
      if (want === 'attached' ? s.count : want === 'detached' ? !s.count : want === 'hidden' ? !s.visible : s.visible) return;
      if (Date.now() > end) throw failure(`${this.name.trim()}: not ${want}`, at);
      await sleep(50);
    }
  }
}

const source = (fn, arg) => typeof fn === 'function' ? `(${fn})(${arg === undefined ? '' : JSON.stringify(arg)})` : String(fn);
const root = new Locator([], '');
const keyName = key => String(key).replace(/ControlOrMeta/g, 'Control').replace(/(^|\+)Key([A-Z])$/, (m, a, b) => a + b.toLowerCase()).replace(/(^|\+)Digit(\d)$/, '$1$2');
const page = {
  mouse: {
    move: (x, y, o = {}) => call('mouse', 'move', x, y, 'left', o.steps || 1),
    down: (o = {}) => call('mouse', 'Pressed', 0, 0, o.button || 'left', o.clickCount || 1),
    up: (o = {}) => call('mouse', 'Released', 0, 0, o.button || 'left', o.clickCount || 1),
    wheel: (x, y) => call('wheel', x, y),
    async click(x, y, o = {}) { await this.move(x, y); for (let n = 1; n <= (o.clickCount || 1); n++) { await this.down({ ...o, clickCount: n }); if (o.delay) await sleep(o.delay); await this.up({ ...o, clickCount: n }); } },
    dblclick(x, y) { return this.click(x, y, { clickCount: 2 }); },
  },
  keyboard: { press: key => call('press', keyName(key)), down: key => call('hold', keyName(key), true), up: key => call('hold', keyName(key), false), type: text => call('type', text), insertText: text => call('insert', text) },
  async evaluate(fn, arg) {
    // JSON: a DOMRect has its numbers only there
    const run = typeof fn === 'function' ? `(async () => { const v = await ${source(fn, arg)}; return v && typeof v === 'object' ? JSON.parse(JSON.stringify(v)) : v; })()` : String(fn);
    const v = await call('evaluate', run);
    return v && v.karoxNumber ? Number(v.karoxNumber) : v && v.karoxUndefined ? undefined : v;
  },
  $eval: (css, fn, arg) => page.evaluate(`(${fn})(document.querySelector(${JSON.stringify(css)}), ${JSON.stringify(arg)})`),
  $$eval: (css, fn, arg) => page.evaluate(`(${fn})([...document.querySelectorAll(${JSON.stringify(css)})], ${JSON.stringify(arg)})`),
  goto: async to => { const how = [fresh, !went]; went = true; await call('goto', to === undefined ? '' : String(to), ...how); },
  async goBack() { await call('evaluate', 'history.back()'); await page.waitForTimeout(150); },
  async goForward() { await call('evaluate', 'history.forward()'); await page.waitForTimeout(150); },
  async waitForURL(want, o = {}) {
    const at = new Error(), how = typeof want === 'string' ? new RegExp('^' + want.replace(/[.+^${}()|[\]\\?]/g, '\\$&').replace(/\*\*/g, '\0').replace(/\*/g, '[^/]*').replace(/\0/g, '.*') + '$') : want;
    for (const end = Date.now() + Math.min(o.timeout || 5000, 15000); ;) {
      await call('where'); if (typeof how === 'function' ? how(new URL(address)) : how.test(address)) return;
      if (Date.now() > end) throw failure(`waitForURL: expected ${show(want)}, got ${show(address)}`, at);
      await sleep(50);
    }
  },
  addInitScript: (fn, arg) => call('init', source(fn, arg)), reload: () => call('reload'),
  setViewportSize: s => call('size', s.width, s.height),
  emulateMedia: (o = {}) => call('media', { ...(o.colorScheme ? { 'prefers-color-scheme': o.colorScheme } : { 'prefers-color-scheme': 'light' }), ...(o.reducedMotion ? { 'prefers-reduced-motion': o.reducedMotion } : {}) }, o.media),
  waitForTimeout: async ms => { await sleep(ms); await call('where'); }, waitForLoadState: async () => {},
  waitForSelector: (css, o) => root.locator(css).waitFor(o),
  async waitForFunction(fn, arg, o = {}) {
    const at = new Error();
    for (const end = Date.now() + Math.min(o.timeout || 5000, 15000); ;) {
      const v = await page.evaluate(source(fn, arg)); if (v) return v;
      if (Date.now() > end) throw failure('waitForFunction: never true', at);
      await sleep(50);
    }
  },
  screenshot: async () => { console.log('page.screenshot takes no picture here: page_screenshot does'); },
  title: () => page.evaluate('document.title'), content: () => page.evaluate('document.documentElement.outerHTML'),
  async waitForEvent(event) {
    if (event === 'dialog') return new Promise(ok => handlers.push({ once: true, fn: d => { ok(d); return Promise.race([d.done, sleep(2000)]); } }));
    if (event !== 'download') throw new Error(`waitForEvent knows 'download' and 'dialog', not '${event}'`);
    const file = await call('download'), path = '/downloads/' + file.name; files.set(path, file.text);
    return { suggestedFilename: () => file.name, path: async () => path, text: async () => file.text, failure: async () => null };
  },
  url: () => address,
  on: (event, fn) => { if (event === 'dialog') handlers.push({ fn }); }, once: (event, fn) => { if (event === 'dialog') handlers.push({ fn, once: true }); },
  dragAndDrop: (a, b, o) => root.locator(a).dragTo(root.locator(b), o),
};
for (const name of ['locator', 'getByText', 'getByRole', 'getByLabel', 'getByPlaceholder', 'getByTitle', 'getByTestId']) page[name] = (...a) => root[name](...a);
for (const name of ['click', 'dblclick', 'hover', 'fill', 'type', 'press', 'focus', 'selectOption', 'check', 'uncheck', 'setChecked', 'innerText', 'textContent',
  'innerHTML', 'getAttribute', 'inputValue', 'isChecked', 'isDisabled', 'isEnabled', 'isVisible', 'isHidden']) page[name] = (css, ...a) => root.locator(css)[name](...a);
// a call this page object does not have is named, not "undefined is not a function"
const strict = (object, name) => new Proxy(object, { get(o, key) { if (key in o || typeof key === 'symbol' || key === 'then' || key === 'toJSON') return o[key];
  throw new Error(`${name}.${String(key)} is not available here; ${name} has ${Object.keys(o).join(', ')}`); } });
const thePage = strict(page, 'page');

class Like { constructor(name, test) { this.name = name; this.test = test; } toJSON() { return this.name; } }  // expect.any(Number), ...
const same = (a, b) => { if (b instanceof Like) return b.test(a); if (Object.is(a, b)) return true; if (typeof a !== 'object' || typeof b !== 'object' || !a || !b || Array.isArray(a) !== Array.isArray(b)) return false;
  const ka = Object.keys(a).filter(k => a[k] !== undefined), kb = Object.keys(b).filter(k => b[k] !== undefined); return ka.length === kb.length && ka.every(k => same(a[k], b[k])); };
const squash = t => String(t === null || t === undefined ? '' : t).replace(/\s+/g, ' ').trim();
const fits = (text, want, part) => want instanceof RegExp ? want.test(text) : part ? squash(text).includes(squash(want)) : squash(text) === squash(want);
const VALUES = {
  toBe: (v, w) => Object.is(v, w), toEqual: same, toStrictEqual: same, toBeCloseTo: (v, w, d = 2) => Math.abs(v - w) < 10 ** -d / 2,
  toBeGreaterThan: (v, w) => v > w, toBeGreaterThanOrEqual: (v, w) => v >= w, toBeLessThan: (v, w) => v < w, toBeLessThanOrEqual: (v, w) => v <= w,
  toContain: (v, w) => (typeof v === 'string' || Array.isArray(v)) && v.includes(w), toContainEqual: (v, w) => v.some(x => same(x, w)), toMatch: (v, w) => w instanceof RegExp ? w.test(v) : String(v).includes(w),
  toBeTruthy: v => !!v, toBeFalsy: v => !v, toBeNull: v => v === null, toBeUndefined: v => v === undefined, toBeDefined: v => v !== undefined, toBeNaN: v => Number.isNaN(v),
  toHaveLength: (v, w) => v.length === w, toHaveProperty: (v, k, w) => k in v && (w === undefined || same(v[k], w)),
  toMatchObject: (v, w) => Object.keys(w).every(k => same(v[k], w[k])),
};
const many = (l, w, part) => async () => { const got = await l.allTextContents(); return [got.length === w.length && w.every((x, i) => fits(got[i], x, part)), got]; };
const one = (l, pick, test, arg) => async () => { const s = await l.state(arg); return s.count ? [test(pick(s)), pick(s)] : [false, 'no such element', true]; };
const STATES = {
  toHaveText: (l, w) => Array.isArray(w) ? many(l, w) : one(l, s => s.text, t => fits(t, w)),
  toContainText: (l, w) => Array.isArray(w) ? many(l, w, true) : one(l, s => s.text, t => fits(t, w, true)),
  toHaveValue: (l, w) => one(l, s => s.value, v => w instanceof RegExp ? w.test(v) : v === String(w)),
  toHaveCount: (l, w) => async () => { const n = await l.count(); return [n === w, n]; },
  toBeVisible: l => async () => { const s = await l.state(); return [!!s.visible, s.count ? (s.visible ? 'visible' : 'hidden') : 'no such element']; },
  toBeHidden: l => async () => { const s = await l.state(); return [!s.visible, s.visible ? 'visible' : 'hidden']; },
  toBeAttached: l => async () => { const n = await l.count(); return [n > 0, n]; },
  toBeChecked: (l, o) => one(l, s => s.checked, c => c === !(o && o.checked === false)),
  toBeDisabled: l => one(l, s => s.disabled, d => d), toBeEnabled: l => one(l, s => !s.disabled, e => e), toBeFocused: l => one(l, s => s.focused, f => f),
  toBeEmpty: l => one(l, s => s.value === null ? s.text : s.value, t => !t),
  toHaveAttribute: (l, n, w) => one(l, s => s.attribute, a => w === undefined ? a !== null : a !== null && (w instanceof RegExp ? w.test(a) : a === w), { attribute: n }),
  toHaveClass: (l, w) => one(l, s => s.classes, c => w instanceof RegExp ? w.test(c) : squash(c) === squash(w)),
  toContainClass: (l, w) => one(l, s => s.classes, c => w.split(/\s+/).every(x => c.split(/\s+/).includes(x))),
  toHaveCSS: (l, n, w) => one(l, s => s.css, c => w instanceof RegExp ? w.test(c) : c === w, { css: n }),
};
function claim(what, message, isSoft, read) {
  const make = no => {
    const known = what instanceof Locator ? STATES : what === thePage ? { toHaveTitle: (p, w) => async () => { const t = await page.title(); return [fits(t, w), t]; },
      toHaveURL: (p, w) => async () => { const t = await page.evaluate('location.href'); return [w instanceof RegExp ? w.test(t) : t === w, t]; } } : VALUES;
    return new Proxy({}, { get(_, name) {
      if (name === 'not' && !no) return make(true);
      if (typeof name === 'symbol' || name === 'then') return undefined;
      if (!known[name]) throw new Error(`expect(...).${name} is not available here; there is ${Object.keys(known).join(', ')}`);
      return (...args) => {
        const at = new Error();
        const fail = got => { const e = failure(`${message ? message + ': ' : ''}${what instanceof Locator ? what.name.trim() + ': ' : ''}expected ${no ? 'not ' : ''}${name.replace(/^to(Be|Have|Equal|Match)?/, '').replace(/([A-Z])/g, ' $1').trim().toLowerCase()}${args.length ? ' ' + args.map(show).join(', ') : ''}, got ${show(got)}`.replace(/  +/g, ' '), at);
          failed = true; if (isSoft) soft.push(e); if (!isSoft || soft.length >= SHOWN) throw e; };
        if (known === VALUES && !read) { if (!!VALUES[name](what, ...args) === no) fail(what); return; }
        const probe = known === VALUES ? async () => { const v = await read(); return [VALUES[name](v, ...args), v]; } : known[name](what, ...args);
        const work = (async () => { for (const end = patience(); ;) { const [good, got, missing] = await probe();
          if (!!good !== no && !missing) return; if (Date.now() > end) return fail(got); await sleep(50); } })();
        work.catch(() => {}); loose.push(work); return work;
      };
    } });
  };
  return make(false);
}
const expect = (what, message) => claim(what, message, false);
expect.soft = (what, message) => claim(what, message, true);
expect.anything = () => new Like('anything', v => v !== null && v !== undefined);
expect.any = type => new Like('any ' + type.name, v => v instanceof type || typeof v === type.name.toLowerCase());
expect.stringContaining = part => new Like('text with ' + part, v => typeof v === 'string' && v.includes(part));
expect.stringMatching = how => new Like('text like ' + how, v => typeof v === 'string' && new RegExp(how).test(v));
expect.closeTo = (n, d = 2) => new Like('about ' + n, v => Math.abs(v - n) < 10 ** -d / 2);
expect.arrayContaining = list => new Like('a list with ' + show(list), v => Array.isArray(v) && list.every(x => v.some(y => same(y, x))));
expect.objectContaining = part => new Like('an object with ' + show(part), v => !!v && Object.keys(part).every(k => same(v[k], part[k])));
expect.poll = (read, message) => claim(undefined, typeof message === 'string' ? message : '', false, read);

function test(name, options, fn) { if (typeof options === 'function') fn = options; tests.push({ name: [...scope.map(s => s.name), name].join(' > '), fn, before: [...before], after: [...after] }); }
test.skip = name => { if (typeof name === 'string') tests.push({ name, skip: true }); };
test.only = (name, options, fn) => { test(name, options, fn); tests[tests.length - 1].only = true; }; test.fixme = test.skip; test.setTimeout = test.slow = () => {}; test.expect = expect; test.use = () => {};
test.describe = (name, fn) => { if (typeof name === 'function') { fn = name; name = ''; } const b = before.length, a = after.length; scope.push({ name }); fn(); scope.pop(); before.length = b; after.length = a; };
test.describe.serial = test.describe.parallel = test.describe; test.describe.configure = () => {};
test.beforeEach = fn => before.push(fn); test.afterEach = fn => after.push(fn);
test.beforeAll = fn => before.push(fn); test.afterAll = () => {};
test.step = async (name, fn) => fn();
window.__karoxTests = () => { const only = tests.some(t => t.only); return tests.map(t => [t.name, !!t.skip || (only && !t.only)]); };
window.__karoxRun = async (number, url) => {
  const t = tests[number], given = { page: thePage };
  logs = [];
  handlers = []; loose = []; soft = []; fresh = true; went = false; failed = false; address = url;
  const errors = [];
  try { for (const fn of t.before) await fn(given); await t.fn(given); for (const fn of t.after) await fn(given); } catch (e) { errors.push(e); }
  for (const r of await Promise.allSettled(loose)) if (r.status === 'rejected' && !errors.includes(r.reason)) errors.push(r.reason);
  return [[...soft, ...errors].map(e => where(e) + (e && e.message || String(e))).slice(0, SHOWN).join(' | '), logs.map(l => `LOG ${JSON.stringify(t.name)}: ${l}`)];
};
const process = { cwd: () => folder, env: {}, platform: 'linux', argv: [] };
Object.assign(window, { fs, path, url, process, pathToFileURL: url.pathToFileURL, fileURLToPath: url.fileURLToPath, require: name => { const known = { path, url, process }[name.replace(/^node:/, '')]; if (known) return known; if (/^(node:)?fs(\/promises)?$/.test(name)) return /promises/.test(name) ? fs.promises : fs; throw new Error(`require('${name}') is not available here`); }, test, it: test, describe: test.describe, beforeEach: test.beforeEach, afterEach: test.afterEach, expect, page: thePage });
})()"""
