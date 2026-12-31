"""The page as the model reads it: all of it, or what changed."""

from __future__ import annotations

import difflib
import json
from typing import TYPE_CHECKING, Any

from karox6.browser.chrome import Chrome
from karox6.browser.tab import Tab
from karox6.tools.base import ToolResult, failure

if TYPE_CHECKING:
    from karox6.tools.web import BrowserTool

SNAPSHOT_CHARS = 6000
FULL_CHARS = 40_000
DIFF_SHARE = 0.6  # a diff bigger than this share of the page: show the page instead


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


def changed_lines(old: list[str], new: list[str]) -> list[str]:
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


def _page_text(
    tab: Tab, page: dict[str, Any], lines: list[str], header: str, find: str, *, whole_page: bool
) -> tuple[str, str]:
    """Remember this snapshot and omit the unchanged parts when possible."""
    previous = tab.lines
    tab.url = page["url"]
    if not find:
        tab.lines = lines
    navigated = tab.navigated
    tab.navigated = False
    body: str
    if find or whole_page or navigated or previous is None:
        body = _whole(lines, page, find)
    else:
        diff = changed_lines(previous, lines)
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
    return header, body


class PageView:
    def __init__(self, web: BrowserTool) -> None:
        self.web = web
        self.console_seen: dict[str, int] = {}

    async def page(
        self, tab: Tab, said: str, *, full_page: bool = False, find: str = "", full: bool = False
    ) -> ToolResult:
        """``said`` plus the page: whole when asked, after a navigation or when most of it
        changed; otherwise only the lines that changed since the last time."""
        chrome = self.web.chrome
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
            lines = await chrome.refs.with_frames(tab, lines, {**options, "find": None})
        header = _header(chrome, tab, page)
        header, body = _page_text(tab, page, lines, header, find, whole_page=full_page or full)
        parts = [p for p in (said, header, body) if p]
        return ToolResult("\n".join(parts) + self.extras(tab))

    def extras(self, tab: Tab) -> str:
        chrome = self.web.chrome
        notes = chrome.notes + tab.notes
        chrome.notes.clear()
        tab.notes.clear()
        new = tab.console_total - self.console_seen.get(tab.target_id, 0)
        fresh = list(tab.console)[-new:] if new else []
        self.console_seen[tab.target_id] = tab.console_total
        errors = [line for line in fresh if not line.startswith("warning:")]
        if errors:
            shown = errors[-5:]
            more = f" (+{len(errors) - 5} more: action=console)" if len(errors) > 5 else ""
            notes.append("page errors: " + " | ".join(shown) + more)
        return "".join(f"\n[{note}]" for note in notes)

    def tab_list(self) -> str:
        chrome = self.web.chrome
        rows = []
        for number, (target, info) in enumerate(chrome.pages.items(), 1):
            mark = "*" if target == chrome.current else " "
            rows.append(f"{mark}{number}. {info.title[:60] or '(no title)'} - {info.url[:100]}")
        return "Tabs (* = current):\n" + "\n".join(rows) if rows else "No tabs."

    async def gone(self, tab: Tab, ref: str) -> ToolResult:
        """An error for a ref the page no longer has, with the page and its refs now."""
        page = await self.page(tab, "", full_page=True)
        return failure(
            f"{ref} is not on the page any more (it changed): use a ref from the latest page "
            f"text, this one:\n{page.content}"
        )
