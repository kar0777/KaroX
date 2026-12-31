"""The browser process and its tabs, over one CDP connection.

The installed Chrome / Edge runs with KaroX's own profile (logins persist between runs;
the user's everyday profile is never touched), headless unless the user wants to watch
or take over (``show``). It dies with KaroX. Each tab keeps what actions need: requests
in flight (when has the page settled), console errors, an open dialog.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from karox6.browser.cdp import CDP, BrowserError, CDPError
from karox6.browser.events import Events
from karox6.browser.launch import devtools_endpoint, profile_busy, start_browser
from karox6.browser.page_js import PAGE_JS
from karox6.browser.pointer import Input
from karox6.browser.refs import Refs
from karox6.browser.scripts import Scripts, _checked
from karox6.browser.tab import WORLD, PageInfo, Tab
from karox6.browser.ws import ConnectionClosed
from karox6.tools.proc import kill_tree

LONG_POLL_S = 4.0  # a request open longer than this (a stream, a long poll) is not "loading"
QUIET_MS = 250  # the page has not changed for this long: settled
MOVING_S = 1.2  # loaded, no request, only motion left (a clock, a game): waited for this long


class Chrome:
    def __init__(self, executable: str, profile: Path, downloads: Path | None = None) -> None:
        self.executable = executable
        self.profile = profile
        self.downloads = downloads
        self.headless = True
        self.cdp: CDP | None = None
        self.process: subprocess.Popen[bytes] | None = None
        self.pages: dict[str, PageInfo] = {}  # every page target, in creation order
        self.tabs: dict[str, Tab] = {}  # the attached ones
        self.current: str | None = None
        self.new_tabs: list[str] = []
        self.notes: list[str] = []
        self.temporary_profile: Path | None = None
        self.download_names: dict[str, str] = {}
        self._tasks: set[asyncio.Future[Any]] = set()
        self.refs = Refs(self)
        self.events = Events(self)
        self.input = Input(self)
        self.scripts = Scripts(self)

    @property
    def running(self) -> bool:
        return (
            self.cdp is not None
            and not self.cdp.closed
            and self.process is not None
            and self.process.poll() is None
        )

    # -- lifecycle ---------------------------------------------------------------------

    async def start(self, *, headless: bool = True, urls: list[str] | None = None) -> None:
        if self.running and self.headless == headless:
            return
        await self.stop()
        self.headless = headless
        profile = self.profile
        try:
            await self._launch(profile, urls)
        except BrowserError:
            if not profile_busy(profile):
                raise  # a broken browser, not a busy profile: say so
            # The profile is held by another browser (another KaroX): a throwaway one.
            profile = Path(tempfile.mkdtemp(prefix="karox-browser-"))
            self.temporary_profile = profile
            await self._launch(profile, urls)
            self.notes.append(
                "KaroX's browser profile is in use by another KaroX: this browser uses a "
                "temporary profile (no saved logins)."
            )

    async def _launch(self, profile: Path, urls: list[str] | None) -> None:
        self.process = start_browser(
            self.executable, profile, headless=self.headless, urls=urls or ["about:blank"]
        )
        try:
            await self._connect(await devtools_endpoint(self.process, profile))
        except BaseException:
            await self.stop()  # no browser is left running without KaroX
            raise

    async def _connect(self, endpoint: str) -> None:
        try:
            self.cdp = await CDP.connect(endpoint)
        except (OSError, ValueError, ConnectionClosed) as exc:
            raise BrowserError(f"cannot connect to the browser: {exc}") from exc
        self.cdp.listeners.append(self.events.on_event)
        await self.cdp.send("Target.setDiscoverTargets", {"discover": True})
        if self.downloads is not None:
            self.downloads.mkdir(parents=True, exist_ok=True)
            with contextlib.suppress(CDPError):
                await self.cdp.send(
                    "Browser.setDownloadBehavior",
                    {
                        "behavior": "allow",
                        "downloadPath": str(self.downloads),
                        "eventsEnabled": True,
                    },
                )
        targets = await self.cdp.send("Target.getTargets")
        for info in targets.get("targetInfos", []):
            if info.get("type") == "page":
                self.pages[info["targetId"]] = PageInfo(
                    info["targetId"], info.get("url", ""), info.get("title", "")
                )
        if self.pages:
            await self.switch(next(iter(self.pages)))

    async def stop(self) -> None:
        cdp, process = self.cdp, self.process
        self.cdp = None
        self.process = None
        self.pages.clear()
        self.tabs.clear()
        self.current = None
        self.new_tabs.clear()
        self.refs.worlds.clear()
        self.events.top_frames.clear()
        if cdp is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(cdp.send("Browser.close", timeout=5.0), 6.0)
            await cdp.close()
        if process is not None:
            for _ in range(50):
                if process.poll() is not None:
                    break
                await asyncio.sleep(0.1)
            if process.poll() is None:
                await asyncio.to_thread(kill_tree, process.pid)
        if self.temporary_profile is not None:
            await asyncio.to_thread(shutil.rmtree, self.temporary_profile, True)
            self.temporary_profile = None

    # -- tabs ------------------------------------------------------------------------

    async def tab(self) -> Tab:
        if not self.running:
            await self.start(headless=self.headless)
        if self.current and self.current in self.tabs:
            return self.tabs[self.current]
        if not self.pages:
            await self.new_tab("about:blank")
        else:
            await self.switch(next(reversed(self.pages)))
        assert self.current is not None
        return self.tabs[self.current]

    async def new_tab(self, url: str) -> Tab:
        assert self.cdp is not None
        params = {"url": url, "background": True}
        made = await self.cdp.send("Target.createTarget", params)
        target = made["targetId"]
        self.pages.setdefault(target, PageInfo(target, url))
        return await self.switch(target)

    async def switch(self, target: str) -> Tab:
        assert self.cdp is not None
        if target not in self.tabs:
            attached = await self.cdp.send(
                "Target.attachToTarget", {"targetId": target, "flatten": True}
            )
            session = attached["sessionId"]
            known = self.pages.get(target)
            self.tabs[target] = Tab(target, session, url=known.url if known else "")
            if self.headless:
                with contextlib.suppress(CDPError):
                    version = await self.cdp.send("Browser.getVersion")
                    agent = str(version.get("userAgent", "")).replace("HeadlessChrome", "Chrome")
                    await self.cdp.send(
                        "Network.setUserAgentOverride", {"userAgent": agent}, session=session
                    )
            await self._set_up(session)
        self.current = target
        if not self.headless:
            with contextlib.suppress(CDPError):
                await self.cdp.send("Target.activateTarget", {"targetId": target})
        return self.tabs[target]

    async def close_tab(self, target: str) -> None:
        assert self.cdp is not None
        try:
            await self.cdp.send("Target.closeTarget", {"targetId": target})
        except CDPError:
            if self.running:
                raise  # else it was the last tab, and the browser went with it
        self.pages.pop(target, None)
        self.tabs.pop(target, None)
        if self.current == target:
            self.current = None

    def spawn(self, work: Any) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _set_up(self, session: str) -> None:
        """What KaroX needs from the session of a page or of a frame. Frames of other
        sites in it attach as their own sessions."""
        assert self.cdp is not None
        attach = {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True}
        for method, params in (
            ("Page.enable", None),
            ("Runtime.enable", None),
            ("Network.enable", None),
            ("Page.addScriptToEvaluateOnNewDocument", {"source": PAGE_JS, "worldName": WORLD}),
            ("Target.setAutoAttach", attach),
            ("Runtime.runIfWaitingForDebugger", None),
        ):
            with contextlib.suppress(CDPError):
                await self.cdp.send(method, params, session=session)

    def _tab_of(self, session: str | None) -> Tab | None:
        if not session:
            return None
        for tab in self.tabs.values():
            if tab.session == session or session in tab.frames:
                return tab
        return None

    # -- page ------------------------------------------------------------------------

    async def send(
        self,
        tab: Tab,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session: str | None = None,
        **kw: Any,
    ) -> dict[str, Any]:
        if self.cdp is None:
            raise BrowserError("the browser is not running")
        return await self.cdp.send(method, params, session=session or tab.session, **kw)

    async def call(
        self, tab: Tab, expression: str, *, timeout: float = 15.0, session: str | None = None
    ) -> Any:
        """Run ``expression`` in the page (or one of its frames) with KaroX's helpers
        present; its JSON value."""
        frame = tab.frames.get(session or "")
        setup = f"window.__karox.setPrefix({json.dumps(frame.prefix)}); " if frame else ""
        source = f"(() => {{ if (!window.__karox) {{ {PAGE_JS} }} {setup}return {expression}; }})()"
        reply = await self.refs.in_world(
            tab,
            {"expression": source, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
            session=session,
        )
        return _checked(reply).get("value")

    async def settle(self, tab: Tab, *, budget: float = 3.0) -> None:
        """Wait until the page is loaded, has no request in flight and has not changed for
        QUIET_MS, or ``budget`` seconds pass. A page that never stands still (a clock, a
        game) is settled MOVING_S after loading and requests ended. A dialog ends the wait
        (the page is paused)."""
        end = time.monotonic() + budget
        idle_since: float | None = None
        await asyncio.sleep(0.06)
        while time.monotonic() < end:
            if tab.dialog is not None or self.current != tab.target_id:
                return
            now = time.monotonic()
            busy = any(now - started < LONG_POLL_S for started in tab.inflight.values())
            quiet = await self._quiet_ms(tab, None)
            if quiet is None:
                idle_since = None
                await asyncio.sleep(0.1)  # loading, or between documents
                continue
            steady = not tab.loading and now - tab.frames_changed > 0.4
            if busy or not steady:
                idle_since = None
            else:
                # other sites' frames too: one that navigated is a new session that may
                # not have its document yet
                for frame in list(tab.frames.values()):
                    inner = await self._quiet_ms(tab, frame.session)
                    quiet = None if inner is None or quiet is None else min(quiet, inner)
                if quiet is None:
                    idle_since = None
                else:
                    idle_since = idle_since or now
                    if quiet >= QUIET_MS or now - idle_since >= MOVING_S:
                        return
            await asyncio.sleep(0.08)

    async def _quiet_ms(self, tab: Tab, session: str | None) -> float | None:
        """How long this document has not changed; None while it loads or is not there."""
        try:
            state = await self.call(
                tab,
                "[document.readyState, window.__karox.quiet()]",
                timeout=1.0 if session else 2.0,
                session=session,
            )
        except BrowserError:
            return None
        return None if not state or state[0] == "loading" else float(state[1])

    async def goto(self, tab: Tab, url: str) -> None:
        reply = await self.send(tab, "Page.navigate", {"url": url}, timeout=30.0)
        if reply.get("errorText"):
            raise BrowserError(f"could not open {url}: {reply['errorText']}")
        await self.settle(tab, budget=15.0)

    async def _unless_dialog(
        self, tab: Tab, method: str, params: dict[str, Any], **kw: Any
    ) -> dict[str, Any] | None:
        """An input event or a script; one that opens a dialog gets its answer only once
        the dialog is closed, so the wait ends when a dialog opens (what was sent is
        delivered): None."""
        sent = asyncio.ensure_future(self.send(tab, method, params, **kw))
        while not sent.done():
            if tab.dialog is not None:
                sent.add_done_callback(lambda f: f.cancelled() or f.exception())
                return None
            await asyncio.wait({sent}, timeout=0.05)
        return sent.result()
