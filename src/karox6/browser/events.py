"""What the browser reports by itself: frames, tabs, downloads, dialogs, errors."""

from __future__ import annotations

import contextlib
import json
import re
import time
from typing import TYPE_CHECKING, Any

from karox6.browser.cdp import CDPError
from karox6.browser.tab import WORLD, Frame, PageInfo, Tab

if TYPE_CHECKING:
    from karox6.browser.chrome import Chrome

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


class Events:
    def __init__(self, chrome: Chrome) -> None:
        self.chrome = chrome
        self.top_frames: dict[str, str] = {}  # session -> its top frame id

    def on_event(self, method: str, params: dict[str, Any], session: str | None) -> None:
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
        elif (tab := self.chrome._tab_of(session)) is not None:
            self._on_tab(tab, method, params, session)

    def _frame_attached(self, params: dict[str, Any], session: str | None) -> None:
        chrome = self.chrome
        info = params.get("targetInfo") or {}
        owner = chrome._tab_of(session)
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
            chrome.spawn(chrome._set_up(frame.session))

    def _frame_gone(self, params: dict[str, Any]) -> None:
        owner = self.chrome._tab_of(params.get("sessionId"))
        if owner is not None:
            gone = params.get("sessionId", "")
            owner.frames.pop(gone, None)
            owner.loading = {k for k in owner.loading if not k.startswith(f"{gone}:")}
            owner.frames_changed = time.monotonic()

    def _on_target(self, method: str, params: dict[str, Any]) -> None:
        chrome = self.chrome
        info = params.get("targetInfo") or {}
        target = info.get("targetId") or params.get("targetId", "")
        if method == "Target.targetCreated" and info.get("type") == "page":
            chrome.pages[target] = PageInfo(target, info.get("url", ""), info.get("title", ""))
            if info.get("openerId"):
                chrome.new_tabs.append(target)
        elif method == "Target.targetInfoChanged" and target in chrome.pages:
            chrome.pages[target].url = info.get("url", "")
            chrome.pages[target].title = info.get("title", "")
        elif method == "Target.targetDestroyed":
            chrome.pages.pop(target, None)
            chrome.tabs.pop(target, None)
            if chrome.current == target:
                chrome.current = None

    def _on_download(self, method: str, params: dict[str, Any]) -> None:
        chrome = self.chrome
        if method == "Browser.downloadWillBegin":
            chrome.download_names[params.get("guid", "")] = params.get("suggestedFilename", "")
        elif method == "Browser.downloadProgress":
            state = params.get("state")
            name = chrome.download_names.get(params.get("guid", ""), "")
            if state == "completed" and chrome.downloads is not None:
                chrome.notes.append(f"downloaded: {chrome.downloads / name}")
            elif state == "canceled":
                chrome.notes.append(f"download canceled: {name}")

    def _on_context(self, method: str, params: dict[str, Any], session: str) -> None:
        """Keep up with KaroX's own script world of each page, which dies with the page."""
        chrome = self.chrome
        if method == "Runtime.executionContextCreated":
            context = params.get("context") or {}
            frame_id = (context.get("auxData") or {}).get("frameId")
            if context.get("name") == WORLD and frame_id == self.top_frames.get(session):
                chrome.refs.worlds[session] = int(context.get("id", 0))
        elif method == "Runtime.executionContextDestroyed":
            if chrome.refs.worlds.get(session) == params.get("executionContextId"):
                chrome.refs.worlds.pop(session, None)
        elif method == "Runtime.executionContextsCleared":
            chrome.refs.worlds.pop(session, None)

    def _on_tab(self, tab: Tab, method: str, params: dict[str, Any], session: str | None) -> None:
        if method == "Network.requestWillBeSent":
            if params.get("type") not in ("WebSocket", "EventSource", "Ping"):
                tab.inflight[params.get("requestId", "")] = time.monotonic()
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            tab.inflight.pop(params.get("requestId", ""), None)
        elif method == "Runtime.consoleAPICalled":
            self._on_console(tab, params)
        elif method == "Runtime.exceptionThrown":
            self._said(tab, f"uncaught: {_thrown(params.get('exceptionDetails') or {})}")
        elif method == "Page.javascriptDialogOpening":
            self._dialog_opened(tab, params, session)
        elif method == "Input.dragIntercepted":
            tab.dragged = params.get("data") or {}
        elif method == "Page.javascriptDialogClosed":
            tab.dialog = None
        else:
            self._on_frame(tab, method, params, session)

    def _on_console(self, tab: Tab, params: dict[str, Any]) -> None:
        if params.get("type") in ("error", "assert", "warning"):
            parts = [_remote_text(arg) for arg in params.get("args", [])]
            kind = "warning" if params.get("type") == "warning" else "error"
            self._said(tab, f"{kind}: {' '.join(parts)[:300]}")

    def _dialog_opened(self, tab: Tab, params: dict[str, Any], session: str | None) -> None:
        kind = params.get("type", "alert")
        message = str(params.get("message", ""))[:300]
        if kind in ("alert", "beforeunload"):
            tab.notes.append(f"the page showed {kind} {message!r} (accepted)")
            self.chrome.spawn(self.answer_dialog(tab, accept=True, session=session))
        else:
            tab.dialog = {"type": kind, "message": message, "session": session}

    def _on_frame(self, tab: Tab, method: str, params: dict[str, Any], session: str | None) -> None:
        if method == "Page.frameStartedLoading":
            tab.loading.add(f"{session}:{params.get('frameId', '')}")
        elif method == "Page.frameStoppedLoading":
            tab.loading.discard(f"{session}:{params.get('frameId', '')}")
        elif method == "Page.navigatedWithinDocument":  # a #part, history.replaceState
            if session == tab.session and params.get("frameId") == self.top_frames.get(session):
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
        if self.chrome.cdp is None:
            return
        answered = tab.dialog
        session = session or (answered or {}).get("session") or tab.session
        params: dict[str, Any] = {"accept": accept}
        if text:
            params["promptText"] = text
        with contextlib.suppress(CDPError):
            await self.chrome.cdp.send("Page.handleJavaScriptDialog", params, session=session)
        if tab.dialog is answered:  # else the page has already opened the next one
            tab.dialog = None
