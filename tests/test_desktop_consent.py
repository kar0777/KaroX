"""What the desktop tool asks before it does it."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from tests.desktop_kit import node, windows_only

from karox6.tools.base import ApprovalRequest, ToolContext
from karox6.tools.desktop import DesktopTool
from karox6.tools.desktop_view import Target
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.shell import detect_shell


def test_controlling_a_window_is_asked_once(tmp_path):
    asked: list[ApprovalRequest] = []
    answer = [False]

    async def approve(request: ApprovalRequest) -> bool:
        asked.append(request)
        return answer[0]

    ctx = ToolContext(
        workspace=tmp_path,
        session_dir=tmp_path / "s",
        files=FileTracker(tmp_path),
        jobs=JobManager(),
        shell=detect_shell(),
        approve=approve,
    )
    tool = DesktopTool()
    target = Target(7, "Mail", "mail.exe", 1)

    async def go() -> None:
        blocked = await tool.consent.window(target, ctx)
        assert blocked is not None
        assert blocked.is_error
        assert blocked.meta["blocked_rule"] == "desktop-control"
        assert asked[-1].summary == 'control the window "Mail" (mail.exe)'
        answer[0] = True
        assert await tool.consent.window(target, ctx) is None
        assert await tool.consent.window(target, ctx) is None
        assert len(asked) == 2  # once allowed, not asked again for that window
        pay = await tool.consent.payment("Buy now", ctx)
        assert pay is None
        assert asked[-1].rule == "desktop-payment"
        answer[0] = False
        pay = await tool.consent.payment("Оплатить заказ", ctx)
        assert pay is not None
        assert pay.meta["blocked_rule"] == "desktop-payment"
        assert await tool.consent.payment("Open file", ctx) is None

    asyncio.run(go())


@windows_only
def test_direct_mode_offers_the_desktop_with_a_confirmation(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_DESKTOP")
    from karox6.mcp.direct import DirectTools

    direct = DirectTools(tmp_path, home=tmp_path / "home", approval_mode="ask")
    specs = {spec["name"]: spec for spec in direct.specs()}
    assert specs["desktop"]["inputSchema"]["properties"]["confirmed"]["type"] == "boolean"
    assert "Use desktop for apps" in direct.instructions
    off = DirectTools(tmp_path, home=tmp_path / "home", desktop=False)
    assert "desktop" not in off.tools


class _TwoGates:
    """A tool with two approval gates in one call, like desktop control + payment."""

    name = "fake"
    description = "fake"
    parameters: dict = {"type": "object", "properties": {"what": {"type": "string"}}}
    read_only = False

    def __init__(self) -> None:
        self.done: list[str] = []
        self.target = "Buy now"

    async def run(self, args, ctx):
        from karox6.tools.base import ToolResult

        for rule, summary in (("control", "control Shop"), ("payment", f"press {self.target}")):
            if not await ctx.approve(ApprovalRequest("fake", summary, rule, "why")):
                return ToolResult("no", is_error=True, meta={"blocked_rule": rule})
        self.done.append(args["what"])
        return ToolResult("done")


class _OneGate(_TwoGates):
    """One payment gate, and a pause after it: two calls overlap."""

    name = "pay"

    async def run(self, args, ctx):
        from karox6.tools.base import ToolResult

        await asyncio.sleep(0)  # both calls read the confirmation before either uses it
        if not await ctx.approve(ApprovalRequest("pay", "press Buy now", "payment", "why")):
            return ToolResult("no", is_error=True, meta={"blocked_rule": "payment"})
        self.done.append(args["what"])
        return ToolResult("done")


def test_a_confirmation_passes_only_the_gate_the_user_saw(tmp_path):
    from karox6.mcp.direct import DirectTools

    direct = DirectTools(tmp_path, home=tmp_path / "home", approval_mode="ask", browser=False)
    tool = _TwoGates()
    direct.tools["fake"] = tool

    async def go() -> None:
        first = await direct.call("fake", {"what": "x"})
        assert "control Shop" in first["content"][0]["text"]
        second = await direct.call("fake", {"what": "x", "confirmed": True})
        assert second["isError"]  # the control gate passed, the payment one was never shown
        assert "press Buy now" in second["content"][0]["text"]
        assert tool.done == []
        tool.target = "Pay 500"  # the same arguments now hit something else
        third = await direct.call("fake", {"what": "x", "confirmed": True})
        assert third["isError"]
        assert tool.done == []
        pay = _OneGate()
        direct.tools["pay"] = pay
        await direct.call("pay", {"what": "y"})  # refused: the user is asked once
        both = await asyncio.gather(
            direct.call("pay", {"what": "y", "confirmed": True}),
            direct.call("pay", {"what": "y", "confirmed": True}),
        )
        assert [r["isError"] for r in both] == [False, True]  # one answer, one use
        assert pay.done == ["y"]

    asyncio.run(go())


def test_keys_and_positions_go_through_the_payment_check(tmp_path):
    asked: list[ApprovalRequest] = []

    async def deny(request: ApprovalRequest) -> bool:
        asked.append(request)
        return False

    ctx = ToolContext(
        workspace=tmp_path,
        session_dir=tmp_path / "s",
        files=FileTracker(tmp_path),
        jobs=JobManager(),
        shell=detect_shell(),
        approve=deny,
    )
    from karox6.tools.desktop_view import nodes_at

    tool = DesktopTool()
    shop = Target(5, "Shop", "shop.exe", 10)
    buy = node("button", "Buy now", invoke=True)
    buy.rect = (100, 100, 200, 140)
    field = node("textbox", "Search", has_value=True)
    field.props[30008] = True  # it has the keyboard
    window = node("window", "Shop", field, buy)
    window.rect = (0, 0, 800, 600)
    shop.nodes = [window, field, buy]
    assert nodes_at(shop.nodes, 150, 120) == [buy]
    assert nodes_at(shop.nodes, 10, 10) == [window]
    price = node("text", "$25.00")  # a label inside the button: the button counts
    price.rect = (110, 110, 150, 130)
    assert nodes_at([window, buy, price], 120, 120) == [price, buy]

    async def go() -> None:
        blocked = await tool.consent.key(shop, None, ctx)  # Enter may press the default button
        assert blocked is not None
        assert asked[-1].summary == 'press "Buy now" in "Shop"'
        tool.consent.allowed.add((5, 10))
        other_app = Target(5, "Mail", "mail.exe", 11)  # the same handle, reused
        assert await tool.consent.window(other_app, ctx) is not None

    asyncio.run(go())


def test_the_browser_opens_only_web_pages_and_allowed_files(monkeypatch, tmp_path):
    from karox6.mcp.direct import DirectTools, OutsideRoot
    from karox6.tools.web import BrowserTool

    fake = tmp_path / "chrome.exe"
    fake.write_text("")
    monkeypatch.setenv("KAROX_BROWSER", str(fake))
    root = tmp_path / "project"
    root.mkdir()
    direct = DirectTools(root, home=tmp_path / "home", desktop=False)
    browser = direct.tools["browser"]
    assert isinstance(browser, BrowserTool)
    outside = (tmp_path / "secret.txt").resolve().as_uri()

    async def go() -> None:
        with pytest.raises(OutsideRoot):
            await browser._open({"url": outside}, direct.ctx)
        with pytest.raises(OutsideRoot):  # a plain Windows path: "C:" is no URL scheme
            await browser._open({"url": str(tmp_path / "secret.txt")}, direct.ctx)
        share = await browser._open({"url": "file://attacker.example/C:/x.html"}, direct.ctx)
        assert share.is_error  # a network share also gets the user's Windows login
        from karox6.tools.web_files import _local_allowed

        assert _local_allowed("https://example.com/", direct.ctx)
        assert _local_allowed((root / "page.html").as_uri(), direct.ctx)
        assert not _local_allowed(outside, direct.ctx)
        assert not _local_allowed("file://host/share/x.html", direct.ctx)
        refused = await browser._open({"url": "chrome://settings"}, direct.ctx)
        assert refused.is_error
        assert "http(s)" in refused.content

    asyncio.run(go())


def _asking(tmp_path, answer=True, wait=0.0):
    asked: list[str] = []

    async def approve(request: ApprovalRequest) -> bool:
        asked.append(request.summary)
        await asyncio.sleep(wait)
        return answer

    ctx = ToolContext(
        workspace=tmp_path,
        session_dir=tmp_path / "s",
        files=FileTracker(tmp_path),
        jobs=JobManager(),
        shell=detect_shell(),
        approve=approve,
    )
    return ctx, asked


def test_one_purchase_is_asked_about_once_per_action(tmp_path):
    ctx, asked = _asking(tmp_path)
    tool = DesktopTool()
    shop = Target(5, "Shop", "shop.exe", 10)
    buy = node("button", "Buy now", invoke=True)
    buy.props[30008] = True  # focused, a button, and the one that was named
    shop.nodes = [node("window", "Shop"), buy, node("text", "Buy now")]
    tool.windows.current, tool.windows.targets[5] = 5, shop

    async def act(args, ctx):
        assert await tool.consent.key(shop, buy, ctx) is None
        assert await tool.consent.payment("Buy now", ctx, "Shop") is None

    tool._run = act
    asyncio.run(tool.run({"action": "press"}, ctx))
    assert asked == ['press "Buy now" in "Shop"']
    asyncio.run(tool.run({"action": "press"}, ctx))  # another action: asked again
    assert len(asked) == 2


def test_the_time_limit_is_for_the_window_not_for_the_users_answer(monkeypatch, tmp_path):
    from karox6.tools import desktop

    monkeypatch.setattr(desktop, "ACTION_TIMEOUT_S", 0.1)
    ctx, _asked = _asking(tmp_path, wait=0.4)
    tool = DesktopTool()

    async def act(args, ctx):
        assert await tool.consent.payment("Buy now", ctx) is None
        return "done"

    tool._run = act
    assert asyncio.run(tool.run({}, ctx)) == "done"

    async def stuck(args, ctx):
        await tool._on(time.sleep, 0.5)

    tool._auto = SimpleNamespace(run=lambda work, *args: work(*args))
    tool._run = stuck
    late = asyncio.run(tool.run({}, ctx))
    assert "did not answer" in late.content
