"""What the browser asks before it does it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tests.web_browser_kit import call_browser, context

from karox6.tools.base import ApprovalRequest, ToolResult
from karox6.tools.shell import detect_shell
from karox6.tools.web import BrowserTool


def test_direct_mode_asks_about_the_refused_step_only(monkeypatch, tmp_path):
    fake = tmp_path / "chrome.exe"
    fake.write_text("")
    monkeypatch.setenv("KAROX_BROWSER", str(fake))
    from karox6.mcp.direct import DirectTools

    direct = DirectTools(tmp_path, home=tmp_path / "home", approval_mode="ask")

    async def refuse(args, ctx):
        await ctx.approve(
            ApprovalRequest(
                tool="browser", summary="click Buy", rule="browser-payment", reason="money"
            )
        )
        return ToolResult("1. Clicked.\n2. Not done", is_error=True, meta={"blocked_rule": "x"})

    monkeypatch.setattr(direct.tools["browser"], "run", refuse)
    reply = asyncio.run(direct.call("browser", {"action": "steps", "steps": [{"action": "back"}]}))
    text = reply["content"][0]["text"]
    assert "1. Clicked." in text
    assert "refused step on its own" in text
    assert not direct._pending


def test_direct_mode_offers_the_browser_with_a_confirmation(monkeypatch, tmp_path):
    fake = tmp_path / "chrome.exe"
    fake.write_text("")
    monkeypatch.setenv("KAROX_BROWSER", str(fake))
    from karox6.mcp.direct import DirectTools

    direct = DirectTools(tmp_path, home=tmp_path / "home", approval_mode="ask")
    specs = {spec["name"]: spec for spec in direct.specs()}
    assert specs["browser"]["annotations"]["openWorldHint"] is True
    assert specs["browser"]["inputSchema"]["properties"]["confirmed"]["type"] == "boolean"
    assert "Use browser for web pages" in direct.instructions
    off = DirectTools(tmp_path, home=tmp_path / "home", browser=False)
    assert "browser" not in off.tools


def test_the_agent_gets_the_browser_when_one_is_installed(monkeypatch, tmp_path):
    from karox6.tools.registry import build_tools

    fake = tmp_path / "chrome.exe"
    fake.write_text("")
    monkeypatch.setenv("KAROX_BROWSER", str(fake))
    tools = {t.name: t for t in build_tools(detect_shell(), home=tmp_path)}
    assert isinstance(tools["browser"], BrowserTool)
    assert tools["browser"].chrome.profile == Path(tmp_path) / "browser" / "profile"
    monkeypatch.setenv("KAROX_BROWSER", "0")
    assert "browser" not in [t.name for t in build_tools(detect_shell())]


def test_a_failed_wait_ends_the_steps_and_a_frame_hides_no_payment(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    (tmp_path / "shop.html").write_text(
        "<title>Shop</title><p id=out>-</p><button onclick=\"out.textContent='gone'\">Go</button>"
        '<iframe srcdoc="<button id=b onclick=&quot;this.textContent=1&quot;>Buy now</button>">'
        "</iframe>",
        encoding="utf-8",
    )

    async def go(call: Any) -> None:
        await call(action="open", url="shop.html")
        steps = [{"action": "wait", "text": "Thanks", "ms": 200}, {"action": "click", "name": "Go"}]
        waited = await call(action="steps", steps=steps)
        assert waited.is_error
        assert "not done" in waited.content
        await call(action="js", code="document.querySelector('iframe').contentWindow.b.focus()")
        pressed = await call(action="press", key="Enter")
        assert not pressed.is_error

    asked: list[Any] = []
    call_browser(tmp_path, go, asked=asked)
    assert asked[-1].rule == "browser-payment"


def test_every_way_to_press_a_button_in_a_foreign_frame_asks_once(tmp_path):
    class Chrome:
        async def call(self, _tab: Any, _script: str) -> str:
            return "frame https://other.test/x"

        async def nothing(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        send = settle = nothing
        input = SimpleNamespace(type_key=nothing, key=nothing)

    ctx, asked = context(tmp_path)
    tool = BrowserTool("chrome", tmp_path / "home")
    tool.chrome = Chrome()  # type: ignore[assignment]
    tab = SimpleNamespace(url="https://shop.test/", dialog=None)

    async def page(_tab: Any, said: str) -> ToolResult:
        return ToolResult(said)

    tool.view.page = page  # type: ignore[method-assign]
    for given, times in (
        ({"text": " "}, 1),
        ({"text": "a b c"}, 1),
        ({"text": "", "submit": True}, 1),
        ({"text": "John Smith\t\n"}, 2),  # the name, and then the button after it
    ):
        before = len(asked)
        asyncio.run(tool.fields.type(tab, given, ctx))  # type: ignore[arg-type]
        assert len(asked) == before + times, given
