"""What the user is asked first: payments, scripts, files that leave the computer."""

from __future__ import annotations

import contextlib
import json
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from karox6.browser.cdp import BrowserError
from karox6.browser.tab import Tab
from karox6.tools.base import PAYMENT, ApprovalRequest, ToolContext, ToolResult

if TYPE_CHECKING:
    from karox6.tools.web import BrowserTool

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


class Gates:
    def __init__(self, web: BrowserTool) -> None:
        self.web = web
        self._js_allowed: set[str] = set()

    async def script(self, tab: Tab, ctx: ToolContext) -> ToolResult | None:
        """Page scripts can click, submit and send anything: asked once per site."""
        host = urlsplit(tab.url).hostname or tab.url
        if host in self._js_allowed:
            return None
        request = ApprovalRequest(
            tool=self.web.name,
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

    async def payment(
        self, tab: Tab, what: str, action: str, ctx: ToolContext, frames: set[str] | None = None
    ) -> ToolResult | None:
        """A click that may spend money is the user's decision: ask first. ``frames``: the
        frames already allowed for this text, so that not every space in it asks."""
        web = self.web
        if not what:
            with contextlib.suppress(BrowserError):
                what = await web.chrome.call(tab, _FOCUSED) or ""
        if not PAYMENT.search(what) and (
            action == "submit the form" or action.startswith("press ")
        ):
            # Enter in a field presses its form's submit button: that button counts.
            with contextlib.suppress(BrowserError):
                submitter = await web.chrome.call(tab, _SUBMITTER) or ""
                if PAYMENT.search(submitter):
                    what = submitter
        closed = what.startswith("frame ") and not action.startswith("click ")
        if closed and frames is not None:
            if what in frames:
                return None
            frames.add(what)
        if not PAYMENT.search(what) and not closed:  # another site's frame: nobody can tell
            return None
        host = urlsplit(tab.url).hostname or tab.url
        hit = "" if what in action else f" ({what[:120]})"
        request = ApprovalRequest(
            tool=web.name,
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

    async def owner(self, tab: Tab, ref: str) -> str:
        """The site of the document that holds ``ref`` (a frame's, not the page's)."""
        expression = (
            f"(() => {{ const el = window.__karox.element({json.dumps(ref)}); "
            "if (!el) return ''; const at = el.ownerDocument.location; "
            "return at.hostname || at.href; })()"
        )
        try:
            return str(await self.web.chrome.refs.call(tab, ref, expression) or "")
        except BrowserError:
            return ""
