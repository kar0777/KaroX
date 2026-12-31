"""Local pages: which files a tab came from, and which it may show."""

from __future__ import annotations

import contextlib
import ipaddress
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

from karox6.browser.cdp import BrowserError
from karox6.tools.base import ToolContext, ToolResult, failure
from karox6.tools.web_spec import ACTIONS, PAGELESS, meant

if TYPE_CHECKING:
    from karox6.tools.web import BrowserTool

# The local files a page was made from, and which loading of the page this is.
_PAGE_FILES = """[performance.timeOrigin, location.protocol !== 'file:' ? [] : [...new Set([
  location.href, ...[...document.scripts].map(s => s.src),
  ...[...document.styleSheets].map(s => s.href || ''),
  ...performance.getEntriesByType('resource').map(e => e.name)])]
  .filter(u => u.startsWith('file:')).slice(0, 60)]"""


def page_address(wanted: Any, ctx: ToolContext) -> str | ToolResult:
    """The full address of ``url=``: a web address, a local server or a file."""
    raw = str(wanted or "").strip()
    if not raw:
        return failure("url= is missing")
    url = raw
    # Two letters at least: "C:" starts a Windows path, not a scheme. Digits after the
    # colon are a port: localhost:3000.
    scheme = re.match(r"^([a-z][a-z0-9+.-]+):(?!\d+(?:[/?#]|$))", raw, re.IGNORECASE)
    if scheme and scheme.group(1).lower() == "file":
        parts = urlsplit(raw)
        if parts.netloc not in ("", "localhost"):
            # \\host\share: another computer, which also gets the user's login
            return failure("open takes files on this computer, not on a network share")
        # outside the allowed root: refused like read
        url = ctx.resolve(url2pathname(parts.path)).resolve().as_uri()
        url += re.sub(r"^[^?#]*", "", raw)
    elif scheme and scheme.group(1).lower() not in ("http", "https", "about"):
        return failure(f"open takes http(s) addresses and files, not {scheme.group(1)}:")
    if not scheme:
        path = ctx.resolve(raw.split("#")[0].split("?")[0])
        if path.is_file():
            url = path.resolve().as_uri() + raw[len(raw.split("#")[0].split("?")[0]) :]
        else:
            url = ("http://" if _local_host(raw) else "https://") + raw
    return url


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


def _same_page(one: str, other: str) -> bool:
    """Whether two addresses are the same page, whatever the place on it."""
    return unquote(one.partition("#")[0]) == unquote(other.partition("#")[0])


def _changed_at(path: str) -> int:
    """When a file was last written (0: it cannot be read now)."""
    try:
        return os.stat(path).st_mtime_ns
    except (OSError, ValueError):
        return 0


class PageFiles:
    def __init__(self, web: BrowserTool) -> None:
        self.web = web
        self.opened: set[str] = set()  # tabs that got a page by action=open
        # tab -> which loading of its page, and the page's files with their times by then
        self._known: dict[str, tuple[float, dict[str, int]]] = {}

    async def ready(self, args: dict[str, Any], ctx: ToolContext) -> str | ToolResult:
        """The page an action is about. The browser is not page_screenshot: with no page of
        its own yet it opens the one looked at last, and a page whose files have changed
        since is loaded again, or a check would tell of the old one. Says what it did."""
        first = args
        if args.get("action") == "steps":
            steps = args.get("steps")
            first = steps[0] if isinstance(steps, list) and steps else {}
            first = meant(first) if isinstance(first, dict) else {}
        action = first.get("action", "open")
        if action in PAGELESS or action not in ACTIONS:  # an unknown one is refused later
            return ""
        chrome = self.web.chrome
        tab = await chrome.tab()
        if tab.dialog is not None:
            return ""
        none_yet = tab.url in ("", "about:blank") and tab.target_id not in self.opened
        wanted = ""
        if named := args.get("url") or first.get("url"):
            address = page_address(named, ctx)
            if isinstance(address, ToolResult):
                return address
            wanted = "" if _same_page(address, tab.url) else address
        elif none_yet and not (wanted := self.web.looked_at()):
            return failure("no page is open in the browser: action=open url=... first")
        if wanted:
            await chrome.goto(tab, wanted)
            tab.url = await chrome.call(tab, "location.href")
            why = ": the browser had no page yet" if none_yet else ""
            return f"[opened {tab.url}{why}]\n"
        _loading, files = self._known.get(tab.target_id, (0.0, {}))
        changed = [Path(f).name for f, then in files.items() if _changed_at(f) not in (0, then)]
        if not changed:
            return ""
        await chrome.send(tab, "Page.reload")
        await chrome.settle(tab, budget=15.0)
        return (
            f"[{', '.join(changed[:4])} changed after the browser had loaded the page: it was "
            "loaded again first, so its state and refs are new]\n"
        )

    async def remember(self) -> None:
        """Which files the page came from; their times are kept from the first look at one
        loading of the page, so no later look hides a change."""
        chrome = self.web.chrome
        tab = chrome.tabs.get(chrome.current or "") if chrome.running else None
        if tab is None or tab.dialog is not None:
            return
        with contextlib.suppress(BrowserError):
            loading, urls = await chrome.call(tab, _PAGE_FILES, timeout=2.0)
            before, known = self._known.get(tab.target_id, (0.0, {}))
            if before != loading:
                known = {}
            for url in urls:
                path = url2pathname(urlsplit(url).path)
                if path not in known:
                    known[path] = _changed_at(path)
            self._known[tab.target_id] = (loading, known)

    async def close_outside(self, ctx: ToolContext) -> str:
        """A link or script can take a tab from an allowed file to any other: such a
        tab is closed, and its address returned."""
        web = self.web
        if not web.chrome.running:
            return ""
        outside = ""
        for target, page in list(web.chrome.pages.items()):
            if not _local_allowed(page.url, ctx):
                outside = page.url
                with contextlib.suppress(BrowserError):
                    await web.chrome.close_tab(target)
        return outside
