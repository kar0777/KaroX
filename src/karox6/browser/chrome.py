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
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from karox6.browser.cdp import CDP, BrowserError, CDPError
from karox6.browser.page_js import PAGE_JS
from karox6.browser.ws import ConnectionClosed
from karox6.lifetime import join_karox_job
from karox6.tools.base import split_keys
from karox6.tools.proc import kill_tree

START_TIMEOUT_S = 20.0
WINDOW = (1280, 800)
LONG_POLL_S = 4.0  # a request open longer than this (a stream, a long poll) is not "loading"
QUIET_MS = 250  # the page has not changed for this long: settled
MOVING_S = 1.2  # loaded, no request, only motion left (a clock, a game): waited for this long
WORLD = "karox"  # the isolated world KaroX's page helpers run in


def _checked(reply: dict[str, Any]) -> dict[str, Any]:
    """The value of a Runtime reply; an exception in the page is an error here."""
    if details := reply.get("exceptionDetails"):
        thrown = details.get("exception") or {}
        text = thrown.get("description") or thrown.get("value") or details.get("text")
        raise BrowserError(f"{str(text)[:600]}")
    return reply.get("result") or {}


@dataclass
class Tab:
    target_id: str
    session: str
    inflight: dict[str, float] = field(default_factory=dict)
    console: deque[str] = field(default_factory=lambda: deque(maxlen=40))
    console_total: int = 0  # messages so far, also those no longer kept
    dialog: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)  # said once with the next result
    lines: list[str] | None = None  # the last snapshot, for diffs
    url: str = ""
    navigated: bool = False  # a new document since the last snapshot
    shot_scale: float = 1.0  # screenshot pixels per CSS pixel
    header: str = ""  # the page line last shown (said again only when it changes)
    frames: dict[str, Frame] = field(default_factory=dict)  # by session
    frame_count: int = 0
    loading: set[str] = field(default_factory=set)  # frame ids between start and stop
    frames_changed: float = 0.0  # when a frame last came or went
    dragged: dict[str, Any] | None = None  # what a native drag in progress carries


@dataclass
class Frame:
    """Another site's frame in the page: its own process and CDP session. Its refs carry
    its prefix (f1e3); ``parent_ref`` is its <iframe> in ``parent_session``."""

    session: str
    target_id: str
    prefix: str
    parent_session: str
    parent_ref: str = ""


_FRAME_REF = re.compile(r"^(f\d+)e\d+$")


@dataclass
class PageInfo:
    target_id: str
    url: str = ""
    title: str = ""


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
        self._worlds: dict[str, int] = {}  # session -> KaroX's world in its top frame
        self._top_frames: dict[str, str] = {}  # session -> its top frame id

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
            if not _profile_busy(profile):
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
        profile.mkdir(parents=True, exist_ok=True)
        port_file = profile / "DevToolsActivePort"
        with contextlib.suppress(OSError):
            port_file.unlink()
        width, height = WINDOW
        argv = [
            self.executable,
            f"--user-data-dir={profile}",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-session-crashed-bubble",
            "--hide-crash-restore-bubble",
            "--disable-features=Translate,MediaRouter,OptimizationHints",
            f"--window-size={width},{height}",
        ]
        if self.headless:
            argv.append("--headless=new")
        argv += urls or ["about:blank"]
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        join_karox_job()  # Windows: the browser dies with KaroX, however KaroX ends
        try:
            self.process = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **kwargs,
            )
        except OSError as exc:
            raise BrowserError(f"cannot start the browser: {exc}") from exc
        try:
            await self._connect(self.process, port_file)
        except BaseException:
            await self.stop()  # no browser is left running without KaroX
            raise

    async def _connect(self, process: subprocess.Popen[bytes], port_file: Path) -> None:
        deadline = time.monotonic() + START_TIMEOUT_S
        endpoint = ""
        while time.monotonic() < deadline:
            with contextlib.suppress(OSError, ValueError):
                lines = port_file.read_text(encoding="utf-8").split()
                if len(lines) >= 2:
                    endpoint = f"ws://127.0.0.1:{int(lines[0])}{lines[1]}"
                    break
            if process.poll() is not None:
                raise BrowserError("the browser exited at start")
            await asyncio.sleep(0.05)
        if not endpoint:
            raise BrowserError(
                f"the browser did not open its DevTools port in {START_TIMEOUT_S:.0f}s"
            )
        try:
            self.cdp = await CDP.connect(endpoint)
        except (OSError, ValueError, ConnectionClosed) as exc:
            raise BrowserError(f"cannot connect to the browser: {exc}") from exc
        self.cdp.listeners.append(self._on_event)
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
        self._worlds.clear()
        self._top_frames.clear()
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

    # -- events ----------------------------------------------------------------------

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
            (
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": PAGE_JS, "worldName": WORLD},
            ),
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

    def _on_event(self, method: str, params: dict[str, Any], session: str | None) -> None:
        if method == "Target.attachedToTarget":
            self._frame_attached(params, session)
        elif method == "Target.detachedFromTarget":
            self._frame_gone(params)
        elif method.startswith("Target."):
            self._on_target(method, params)
        elif method.startswith("Browser.download"):
            self._on_download(method, params)
        elif method.startswith("Runtime.executionContext"):
            if session:
                self._on_context(method, params, session)
        elif (tab := self._tab_of(session)) is not None:
            self._on_tab(tab, method, params, session)

    def _frame_attached(self, params: dict[str, Any], session: str | None) -> None:
        info = params.get("targetInfo") or {}
        owner = self._tab_of(session)
        if owner is not None and info.get("type") == "iframe" and session:
            owner.frame_count += 1
            frame = Frame(
                params.get("sessionId", ""),
                info.get("targetId", ""),
                f"f{owner.frame_count}",
                session,
            )
            owner.frames[frame.session] = frame
            owner.frames_changed = time.monotonic()
            self.spawn(self._set_up(frame.session))

    def _frame_gone(self, params: dict[str, Any]) -> None:
        owner = self._tab_of(params.get("sessionId"))
        if owner is not None:
            gone = params.get("sessionId", "")
            owner.frames.pop(gone, None)
            owner.loading = {k for k in owner.loading if not k.startswith(f"{gone}:")}
            owner.frames_changed = time.monotonic()

    def _on_target(self, method: str, params: dict[str, Any]) -> None:
        info = params.get("targetInfo") or {}
        target = info.get("targetId") or params.get("targetId", "")
        if method == "Target.targetCreated" and info.get("type") == "page":
            self.pages[target] = PageInfo(target, info.get("url", ""), info.get("title", ""))
            if info.get("openerId"):
                self.new_tabs.append(target)
        elif method == "Target.targetInfoChanged" and target in self.pages:
            self.pages[target].url = info.get("url", "")
            self.pages[target].title = info.get("title", "")
        elif method == "Target.targetDestroyed":
            self.pages.pop(target, None)
            self.tabs.pop(target, None)
            if self.current == target:
                self.current = None

    def _on_download(self, method: str, params: dict[str, Any]) -> None:
        if method == "Browser.downloadWillBegin":
            self.download_names[params.get("guid", "")] = params.get("suggestedFilename", "")
        elif method == "Browser.downloadProgress":
            state = params.get("state")
            name = self.download_names.get(params.get("guid", ""), "")
            if state == "completed" and self.downloads is not None:
                self.notes.append(f"downloaded: {self.downloads / name}")
            elif state == "canceled":
                self.notes.append(f"download canceled: {name}")

    def _on_context(self, method: str, params: dict[str, Any], session: str) -> None:
        """Keep up with KaroX's own script world of each page, which dies with the page."""
        if method == "Runtime.executionContextCreated":
            context = params.get("context") or {}
            frame_id = (context.get("auxData") or {}).get("frameId")
            if context.get("name") == WORLD and frame_id == self._top_frames.get(session):
                self._worlds[session] = int(context.get("id", 0))
        elif method == "Runtime.executionContextDestroyed":
            if self._worlds.get(session) == params.get("executionContextId"):
                self._worlds.pop(session, None)
        elif method == "Runtime.executionContextsCleared":
            self._worlds.pop(session, None)

    def _on_tab(self, tab: Tab, method: str, params: dict[str, Any], session: str | None) -> None:
        if method == "Network.requestWillBeSent":
            if params.get("type") not in ("WebSocket", "EventSource", "Ping"):
                tab.inflight[params.get("requestId", "")] = time.monotonic()
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            tab.inflight.pop(params.get("requestId", ""), None)
        elif method == "Runtime.consoleAPICalled":
            if params.get("type") in ("error", "assert", "warning"):
                parts = [_remote_text(arg) for arg in params.get("args", [])]
                kind = "warning" if params.get("type") == "warning" else "error"
                self._said(tab, f"{kind}: {' '.join(parts)[:300]}")
        elif method == "Runtime.exceptionThrown":
            self._said(tab, f"uncaught: {_thrown(params.get('exceptionDetails') or {})}")
        elif method == "Page.javascriptDialogOpening":
            kind = params.get("type", "alert")
            message = str(params.get("message", ""))[:300]
            if kind in ("alert", "beforeunload"):
                tab.notes.append(f"the page showed {kind} {message!r} (accepted)")
                self.spawn(self.answer_dialog(tab, accept=True, session=session))
            else:
                tab.dialog = {"type": kind, "message": message, "session": session}
        elif method == "Input.dragIntercepted":
            tab.dragged = params.get("data") or {}
        elif method == "Page.javascriptDialogClosed":
            tab.dialog = None
        elif method == "Page.frameStartedLoading":
            tab.loading.add(f"{session}:{params.get('frameId', '')}")
        elif method == "Page.frameStoppedLoading":
            tab.loading.discard(f"{session}:{params.get('frameId', '')}")
        elif method == "Page.navigatedWithinDocument":  # a #part, history.replaceState
            if session == tab.session and params.get("frameId") == self._top_frames.get(session):
                tab.url = str(params.get("url") or tab.url)
        elif method == "Page.frameNavigated":
            info = params.get("frame") or {}
            # Another site's frame has its own session, where its root has no parent
            # either: only the tab's own top frame is the page.
            if not info.get("parentId") and session == tab.session:
                tab.navigated = True
                tab.url = info.get("url", "") + info.get("urlFragment", "")
                tab.inflight.clear()

    def _said(self, tab: Tab, line: str) -> None:
        tab.console.append(line)
        tab.console_total += 1

    async def answer_dialog(
        self, tab: Tab, *, accept: bool, text: str = "", session: str | None = None
    ) -> None:
        if self.cdp is None:
            return
        answered = tab.dialog
        session = session or (answered or {}).get("session") or tab.session
        params: dict[str, Any] = {"accept": accept}
        if text:
            params["promptText"] = text
        with contextlib.suppress(CDPError):
            await self.cdp.send("Page.handleJavaScriptDialog", params, session=session)
        if tab.dialog is answered:  # else the page has already opened the next one
            tab.dialog = None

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
        reply = await self._in_world(
            tab,
            {"expression": source, "returnByValue": True, "awaitPromise": True},
            timeout=timeout,
            session=session,
        )
        return _checked(reply).get("value")

    async def _in_world(
        self,
        tab: Tab,
        params: dict[str, Any],
        *,
        timeout: float = 15.0,
        session: str | None = None,
    ) -> dict[str, Any]:
        """Runtime.evaluate in KaroX's isolated world of the session's top frame:
        it shares the page's DOM, not its JavaScript, so a page cannot fake what
        KaroX reads (a \"Buy\" button described as \"Continue\")."""
        where = session or tab.session
        for attempt in range(2):
            context = await self._world(tab, where)
            try:
                return await self.send(
                    tab,
                    "Runtime.evaluate",
                    {**params, "contextId": context},
                    timeout=timeout,
                    session=where,
                )
            except BrowserError as exc:
                # The document changed since: its world went with it.
                self._worlds.pop(where, None)
                if attempt or "context" not in str(exc).lower():
                    raise
        raise AssertionError("unreachable")

    async def _world(self, tab: Tab, session: str) -> int:
        context = self._worlds.get(session)
        if context is not None:
            return context
        tree = await self.send(tab, "Page.getFrameTree", session=session)
        top = ((tree.get("frameTree") or {}).get("frame") or {}).get("id", "")
        self._top_frames[session] = top
        made = await self.send(
            tab,
            "Page.createIsolatedWorld",
            {"frameId": top, "worldName": WORLD},
            session=session,
        )
        context = int(made["executionContextId"])
        self._worlds[session] = context
        return context

    # -- refs, also inside other sites' frames -----------------------------------------

    def frame_of(self, tab: Tab, ref: str) -> Frame | None:
        match = _FRAME_REF.match(ref)
        if not match:
            return None
        frame = next((f for f in tab.frames.values() if f.prefix == match.group(1)), None)
        if frame is None:
            raise BrowserError(f"{ref} was in a frame that is gone; read the page again")
        return frame

    async def on_ref(self, tab: Tab, ref: str, expression: str) -> Any:
        """``expression`` (about ``ref``) in the document that has the element."""
        frame = self.frame_of(tab, ref)
        return await self.call(tab, expression, session=frame.session if frame else None)

    async def _offset(
        self, tab: Tab, frame: Frame | None, *, scroll: bool = True
    ) -> tuple[float, float]:
        """Where a frame's document starts in the page's viewport."""
        where = "rect" if scroll else "box"
        x = y = 0.0
        while frame is not None:
            parent = frame.parent_session if frame.parent_session != tab.session else None
            rect = await self.call(
                tab, f"window.__karox.{where}({json.dumps(frame.parent_ref)})", session=parent
            )
            if not rect:
                raise BrowserError("the frame is not on the page any more")
            x += rect["x"]
            y += rect["y"]
            frame = tab.frames.get(frame.parent_session)
        return x, y

    async def ref_point(self, tab: Tab, ref: str) -> dict[str, Any]:
        frame = self.frame_of(tab, ref)
        dx, dy = await self._offset(tab, frame)
        spot = await self.on_ref(tab, ref, f"window.__karox.point({json.dumps(ref)})")
        if spot and "x" in spot:
            spot["x"] += dx
            spot["y"] += dy
        return spot or {"error": "stale"}

    async def ref_rect(self, tab: Tab, ref: str) -> dict[str, float] | None:
        frame = self.frame_of(tab, ref)
        dx, dy = await self._offset(tab, frame)
        rect: dict[str, float] | None = await self.on_ref(
            tab, ref, f"window.__karox.rect({json.dumps(ref)})"
        )
        if rect:
            rect["x"] += dx
            rect["y"] += dy
        return rect

    async def ref_box(self, tab: Tab, ref: str) -> dict[str, Any] | None:
        """Where the element is now, without scrolling, and the size of the view."""
        dx, dy = await self._offset(tab, self.frame_of(tab, ref), scroll=False)
        box: dict[str, Any] | None = await self.on_ref(
            tab, ref, f"window.__karox.box({json.dumps(ref)})"
        )
        if box:
            box["x"] += dx
            box["y"] += dy
            box["view"] = await self.call(tab, "[innerWidth, innerHeight]")
        return box

    async def ref_object(self, tab: Tab, ref: str) -> tuple[str, str | None]:
        """The element as a remote object (id, session) for DOM commands."""
        frame = self.frame_of(tab, ref)
        session = frame.session if frame else None
        reply = await self._in_world(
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
                    sub = await self.call(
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
            reply = await self._in_world(
                tab,
                {"expression": f"window.__karox.element({json.dumps(ref)})"},
                session=session,
            )
            object_id = (reply.get("result") or {}).get("objectId") or ""
        if not object_id:
            return None
        try:
            node = (
                await self.send(tab, "DOM.describeNode", {"objectId": object_id}, session=session)
            ).get("node") or {}
        except BrowserError:
            return None
        for frame in tab.frames.values():
            if frame.target_id == node.get("frameId"):
                frame.parent_ref = ref
                frame.parent_session = session or tab.session
                return frame
        return None

    async def evaluate(self, tab: Tab, expression: str, *, timeout: float = 15.0) -> Any:
        """The model's own JavaScript. A script with a `return` of its own, or with a name
        the page has too, does not start as written: it runs in a scope of its own then."""
        try:
            return await self._evaluate(tab, expression, timeout=timeout)
        except BrowserError as exc:
            problem = str(exc)
            if problem.startswith("SyntaxError: Illegal return"):
                scoped = f"(async () => {{ {expression}\n}})()"
            elif re.match(r"SyntaxError: Identifier .* already been declared", problem):
                scoped = f"{{ {expression}\n}}"
            else:
                raise
        return await self._evaluate(tab, scoped, timeout=timeout)

    async def _evaluate(self, tab: Tab, expression: str, *, timeout: float) -> Any:
        """A script as written. A promise it ends with is awaited: in
        REPL mode `awaitPromise` covers only the script's own top-level `await`, and the
        promise came back as an empty object."""
        script = {"expression": expression, "awaitPromise": True, "replMode": True}
        answer = await self._unless_dialog(tab, "Runtime.evaluate", script, timeout=timeout)
        if answer is None:
            asked = tab.dialog or {}
            raise BrowserError(
                f"the script waits: the page opened a {asked.get('type')} dialog: "
                f"{asked.get('message')!r}. Answer it with action=dialog accept=true|false; "
                "the script then goes on, without its value here"
            )
        reply = _checked(answer)
        if object_id := reply.get("objectId"):
            try:
                if reply.get("subtype") == "promise":
                    method = "Runtime.awaitPromise"
                    params: dict[str, Any] = {"promiseObjectId": object_id}
                else:
                    method = "Runtime.callFunctionOn"
                    params = {
                        "objectId": object_id,
                        "functionDeclaration": "function () { return this; }",
                    }
                by_value = {**params, "returnByValue": True}
                reply = _checked(await self.send(tab, method, by_value, timeout=timeout))
            finally:
                with contextlib.suppress(BrowserError):
                    await self.send(
                        tab, "Runtime.releaseObject", {"objectId": object_id}, timeout=2.0
                    )
        if "value" in reply:
            return reply["value"]
        return reply.get("description") or reply.get("type")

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

    async def mouse(self, tab: Tab, kind: str, x: float, y: float, **extra: Any) -> None:
        await self.send(tab, "Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, **extra})

    async def click(
        self, tab: Tab, x: float, y: float, *, count: int = 1, button: str = "left"
    ) -> None:
        await self.mouse(tab, "mouseMoved", x, y)
        for number in range(1, count + 1):
            for kind in ("mousePressed", "mouseReleased"):
                params = {"type": kind, "x": x, "y": y, "button": button, "clickCount": number}
                await self._unless_dialog(tab, "Input.dispatchMouseEvent", params)

    async def drag(self, tab: Tab, start: tuple[float, float], end: tuple[float, float]) -> bool:
        """Press at ``start``, move to ``end`` as a hand does, release. True when the page
        used the browser's own drag and drop (draggable, dataTransfer), False when it only
        got mouse and pointer events. The system's drag is intercepted: nothing outside
        the page takes part in it."""
        await self.send(tab, "Input.setInterceptDrags", {"enabled": True})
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
                await self._unless_dialog(
                    tab, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, **held}
                )
                return
            for kind in ("dragOver",) if entered else ("dragEnter", "dragOver"):
                await self._unless_dialog(
                    tab, "Input.dispatchDragEvent", _drag_event(kind, at, tab)
                )
            entered = True

        try:
            await self._unless_dialog(
                tab,
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": start[0], "y": start[1]},
            )
            if tab.dialog is not None:
                return False
            pressed = True
            await self._unless_dialog(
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
                await self._unless_dialog(
                    tab, "Input.dispatchDragEvent", _drag_event("drop", at, tab)
                )
            else:
                await self._unless_dialog(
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
                    await self._unless_dialog(tab, *left)
            tab.dragged = None
            with contextlib.suppress(BrowserError):
                await self._unless_dialog(tab, "Input.setInterceptDrags", {"enabled": False})

    async def key(self, tab: Tab, combo: str) -> None:
        for event in key_events(combo):
            await self._unless_dialog(tab, "Input.dispatchKeyEvent", event)

    async def type_key(self, tab: Tab, char: str) -> None:
        """The key press that types ``char``, for whatever has the focus."""
        for event in typed_events(char):
            await self._unless_dialog(tab, "Input.dispatchKeyEvent", event)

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

    async def screenshot(
        self, tab: Tab, *, clip: dict[str, float] | None = None, full: bool = False
    ) -> bytes:
        import base64

        params: dict[str, Any] = {"format": "jpeg", "quality": 70}
        if clip:  # in the view; a picture's place counts from the top of the page
            left, top = await self.call(tab, "[scrollX, scrollY]")
            params["clip"] = {**clip, "x": clip["x"] + left, "y": clip["y"] + top, "scale": 1}
        elif full:
            size = await self.call(
                tab, "[innerWidth, Math.min(document.documentElement.scrollHeight, 6000)]"
            )
            params["captureBeyondViewport"] = True
            params["clip"] = {"x": 0, "y": 0, "width": size[0], "height": size[1], "scale": 1}
        reply = await self.send(tab, "Page.captureScreenshot", params, timeout=30.0)
        data = base64.b64decode(reply.get("data", ""))
        if not clip and not full:
            width = await self.call(tab, "innerWidth")
            tab.shot_scale = (_jpeg_width(data) or width) / max(width or 1, 1)
        return data


_FRAME = re.compile(r"^\s*at (?:(?:async )?(\S+) \()?.*?([^/\\:()]*):(\d+):\d+\)?$")


def _thrown(details: dict[str, Any]) -> str:
    """An uncaught error in one line, with the calls that led to it."""
    exc = details.get("exception") or {}
    text = str(exc.get("description") or details.get("text") or "uncaught exception")
    first, *rest = text.splitlines() or [""]
    calls = [match for match in map(_FRAME.match, rest) if match][:4]
    where = " < ".join(f"{m[1] + ' ' if m[1] else ''}{m[2]}:{m[3]}" for m in calls)
    if not where and details.get("url"):
        name = str(details["url"]).split("?")[0].rsplit("/", 1)[-1]
        where = f"{name}:{int(details.get('lineNumber', 0)) + 1}"
    return first[:300] + (f" (at {where})" if where else "")


def _remote_text(arg: dict[str, Any]) -> str:
    if "value" in arg:
        value = arg["value"]
        return value if isinstance(value, str) else json.dumps(value)[:200]
    return str(arg.get("description") or arg.get("type") or "")


def _jpeg_width(data: bytes) -> int:
    """The width in a JPEG's SOF header (no image library)."""
    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF:
            return 0
        marker = data[index + 1]
        size = int.from_bytes(data[index + 2 : index + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(data[index + 7 : index + 9], "big")
        index += 2 + size
    return 0


_NAMED = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "esc": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""),
    "space": (" ", "Space", 32, " "),
    "arrowup": ("ArrowUp", "ArrowUp", 38, ""),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, ""),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", "ArrowRight", 39, ""),
    "up": ("ArrowUp", "ArrowUp", 38, ""),
    "down": ("ArrowDown", "ArrowDown", 40, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "right": ("ArrowRight", "ArrowRight", 39, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
}
_MODIFIERS = {"alt": 1, "control": 2, "ctrl": 2, "meta": 4, "cmd": 4, "shift": 8}
_COMMANDS = {"a": "selectAll", "c": "copy", "v": "paste", "x": "cut", "z": "undo"}


def key_events(combo: str) -> list[dict[str, Any]]:
    """CDP key events for "Enter", "Control+A", "Shift+Tab", "F5", "a"."""
    mods, last = split_keys(combo)
    modifiers = 0
    for mod in mods:
        if mod.lower() not in _MODIFIERS:
            raise BrowserError(f"unknown modifier {mod!r}")
        modifiers |= _MODIFIERS[mod.lower()]
    lowered = last.lower()
    commands: list[str] = []
    if lowered in _NAMED:
        key, code, vk, text = _NAMED[lowered]
    elif len(lowered) > 1 and lowered[0] == "f" and lowered[1:].isdigit():
        number = int(lowered[1:])
        key, code, vk, text = f"F{number}", f"F{number}", 111 + number, ""
    elif len(last) == 1:
        key = last
        code, vk = _key_code(last)
        text = "" if modifiers & (1 | 2 | 4) else last
        if modifiers & (2 | 4) and lowered in _COMMANDS:
            commands = [_COMMANDS[lowered]]
    else:
        raise BrowserError(f"unknown key {last!r}")
    down: dict[str, Any] = {
        "type": "keyDown" if text else "rawKeyDown",
        "key": key,
        "code": code,
        "windowsVirtualKeyCode": vk,
        "modifiers": modifiers,
    }
    if text:
        down["text"] = text
    if commands:
        down["commands"] = commands
    up = {
        "type": "keyUp",
        "key": key,
        "code": code,
        "windowsVirtualKeyCode": vk,
        "modifiers": modifiers,
    }
    return [down, up]


def _key_code(char: str) -> tuple[str, int]:
    """The code and number of the US keyboard's key for a letter or digit."""
    if not (char.isascii() and char.isalnum()):
        return "", 0
    return f"{'Key' if char.isalpha() else 'Digit'}{char.upper()}", ord(char.upper())


def typed_events(char: str) -> list[dict[str, Any]]:
    """The key press that types ``char``."""
    if char in ("\n", "\t", " "):
        return key_events({"\n": "Enter", "\t": "Tab", " ": "Space"}[char])
    code, number = _key_code(char)
    press = {
        "key": char,
        "code": code,
        "windowsVirtualKeyCode": number,
        "modifiers": 8 if number and char.isupper() else 0,
    }
    return [{"type": "keyDown", "text": char, **press}, {"type": "keyUp", **press}]


def _drag_event(kind: str, at: tuple[float, float], tab: Tab) -> dict[str, Any]:
    return {"type": kind, "x": at[0], "y": at[1], "data": tab.dragged or {}}


def _profile_busy(profile: Path) -> bool:
    """Another browser runs with this profile: its lock is held."""
    if sys.platform == "win32":
        lock = profile / "lockfile"
        if not lock.exists():
            return False
        try:
            lock.unlink()  # a stale lock goes; a live one cannot be removed
        except PermissionError:
            return True
        except OSError:
            return False
        return False
    return (profile / "SingletonLock").is_symlink()
