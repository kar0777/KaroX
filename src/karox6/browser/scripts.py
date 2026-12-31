"""The model's own JavaScript, run in the page as it would be in the console."""

from __future__ import annotations

import contextlib
import re
from typing import TYPE_CHECKING, Any

from karox6.browser.cdp import BrowserError
from karox6.browser.tab import Tab

if TYPE_CHECKING:
    from karox6.browser.chrome import Chrome


def _checked(reply: dict[str, Any]) -> dict[str, Any]:
    """The value of a Runtime reply; an exception in the page is an error here."""
    if details := reply.get("exceptionDetails"):
        thrown = details.get("exception") or {}
        text = thrown.get("description") or thrown.get("value") or details.get("text")
        raise BrowserError(f"{str(text)[:600]}")
    return reply.get("result") or {}


class Scripts:
    def __init__(self, chrome: Chrome) -> None:
        self.chrome = chrome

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
        chrome = self.chrome
        script = {"expression": expression, "awaitPromise": True, "replMode": True}
        answer = await chrome._unless_dialog(tab, "Runtime.evaluate", script, timeout=timeout)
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
                reply = _checked(await chrome.send(tab, method, by_value, timeout=timeout))
            finally:
                with contextlib.suppress(BrowserError):
                    await chrome.send(
                        tab, "Runtime.releaseObject", {"objectId": object_id}, timeout=2.0
                    )
        if "value" in reply:
            return reply["value"]
        return reply.get("description") or reply.get("type")
