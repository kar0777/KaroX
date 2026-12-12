"""desktop: Windows apps read through UI Automation and used in the background."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import karox6
from karox6.tools.base import ApprovalRequest, ToolContext
from karox6.tools.desktop import DesktopTool, Target, _render, _text_lines
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.shell import detect_shell

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop only")


def node(kind, name="", *children, rid=(), **props):
    """A stand-in for a UI Automation element (no COM)."""
    codes = {
        "value": 30045,
        "has_value": 30043,
        "toggle": 30086,
        "has_toggle": 30041,
        "invoke": 30031,
        "password": 30019,
        "disabled": 30010,
        "text": -1,
        "offscreen": 30022,
    }
    values = {codes[k]: v for k, v in props.items()}
    if "disabled" in props:
        values[30010] = False
    return SimpleNamespace(
        kind=kind,
        name=name,
        rid=rid,
        rect=(0, 0, 10, 10),
        props=values,
        children=list(children),
        prop=values.get,
    )


def form():
    return node(
        "window",
        "Form",
        node("text", "Your name"),
        node("textbox", "Your name", value="Ann", has_value=True),
        node("checkbox", "I agree", invoke=True, has_toggle=True, toggle=1),
        node("combobox", "", node("button", "Open", invoke=True), value="Small", has_value=True),
        node("textbox", "Password", password=True, has_value=True, value="secret"),
        node("button", "Send", invoke=True),
        node("button", "Later", invoke=True, disabled=True),
        node("group", "Hidden", node("button", "Gone"), offscreen=True),
        node("pane", "", node("text", "nothing yet")),
    )


def test_a_window_reads_as_compact_lines_with_refs():
    target = Target(1, "Form", "app.exe", 1)
    lines = _render(form(), target, full=False)
    text = "\n".join(lines)
    assert text.splitlines()[0].startswith('[e1] textbox "Your name" = "Ann"')
    assert "Your name  [e1]" not in text  # the label is the field's name, not a line
    assert '[e2] checkbox "I agree" checked' in text
    assert '[e3] combobox = "Small"' in text
    assert "Open" not in text  # a combo box's own drop-down button
    assert "secret" not in text
    assert "(password)" in text
    assert '"Later" disabled' in text
    assert "Gone" not in text  # off-screen
    assert "nothing yet" in text
    again = _render(form(), target, full=False)  # new objects, same controls
    assert again == lines  # refs stay the same between reads


def test_terminal_text_shows_its_last_lines():
    rows = _text_lines(
        "one   \r\n\r\n\r\ntwo\n" + "\n".join(f"l{i}" for i in range(200)), full=False
    )
    assert rows[-1] == "l199"
    assert len(rows) == 80
    assert _text_lines("a  \n\n\n\nb\n\n", full=True) == ["a", "", "b"]
    target = Target(1, "Term", "wt.exe", 1)
    lines = _render(
        node("window", "Term", node("text", "Terminal", text="$ ls\nfile")), target, full=False
    )
    assert lines == ['text "Terminal":', "  $ ls", "  file"]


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
        blocked = await tool._permission(target, ctx)
        assert blocked is not None
        assert blocked.is_error
        assert blocked.meta["blocked_rule"] == "desktop-control"
        assert asked[-1].summary == 'control the window "Mail" (mail.exe)'
        answer[0] = True
        assert await tool._permission(target, ctx) is None
        assert await tool._permission(target, ctx) is None
        assert len(asked) == 2  # once allowed, not asked again for that window
        pay = await tool._payment("Buy now", ctx)
        assert pay is None
        assert asked[-1].rule == "desktop-payment"
        answer[0] = False
        pay = await tool._payment("Оплатить заказ", ctx)
        assert pay is not None
        assert pay.meta["blocked_rule"] == "desktop-payment"
        assert await tool._payment("Open file", ctx) is None

    asyncio.run(go())


def test_input_never_takes_the_users_keyboard_mouse_or_foreground():
    """The KaroX 5 rule: background input only. No global injection, no focus stealing."""
    package = Path(karox6.__file__).parent
    sources = [*package.joinpath("desktop").glob("*.py"), package / "tools" / "desktop.py"]
    forbidden = re.compile(
        r"(SendInput|keybd_event|mouse_event|SetForegroundWindow|BringWindowToTop|"
        r"SetActiveWindow|AttachThreadInput|SetCursorPos|SwitchToThisWindow|AllowSetForegroundWindow"
        r"|ShowWindow|SetFocus)\s*[(\"']"
    )
    for source in sources:
        found = forbidden.findall(source.read_text(encoding="utf-8"))
        assert not found, f"{source.name} uses {found}"
    uia = package.joinpath("desktop", "uia.py").read_text(encoding="utf-8")
    assert "SET_AUTO_SET_FOCUS, 0" in uia  # pattern calls must not focus their target


@windows_only
def test_pattern_properties_count_only_with_the_pattern():
    from karox6.desktop import uia

    props = uia.clean(
        {uia.HAS_TOGGLE: False, uia.TOGGLE_STATE: 2, uia.HAS_VALUE: True, uia.VALUE: "x"}
    )
    assert props[uia.TOGGLE_STATE] is None  # UIA's default "indeterminate", not a state
    assert props[uia.VALUE] == "x"


@windows_only
def test_key_names_become_virtual_keys():
    from karox6.desktop import win

    assert win.key_codes("Enter") == ([], 0x0D)
    assert win.key_codes("Control+Shift+F5") == ([0x11, 0x10], 0x74)
    assert win.key_codes("ArrowDown") == ([], 0x28)
    with pytest.raises(ValueError, match="modifier"):
        win.key_codes("Hyper+X")


def test_the_agent_gets_the_desktop_tool_on_windows(monkeypatch):
    from karox6.tools.registry import build_tools

    monkeypatch.delenv("KAROX_DESKTOP")
    names = [t.name for t in build_tools(detect_shell())]
    assert ("desktop" in names) == (sys.platform == "win32")
    monkeypatch.setenv("KAROX_DESKTOP", "0")
    assert "desktop" not in [t.name for t in build_tools(detect_shell())]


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


FORM = r"""
Add-Type -AssemblyName System.Windows.Forms
$f = New-Object System.Windows.Forms.Form
$f.Text = "KaroX Desktop Test {tag}"
$f.Width = 420; $f.Height = 300
$lbl = New-Object System.Windows.Forms.Label
$lbl.Text = "Your name"; $lbl.Left = 10; $lbl.Top = 14; $lbl.Width = 80
$box = New-Object System.Windows.Forms.TextBox
$box.Left = 100; $box.Top = 10; $box.Width = 200
$chk = New-Object System.Windows.Forms.CheckBox
$chk.Text = "I agree"; $chk.Left = 10; $chk.Top = 44
$combo = New-Object System.Windows.Forms.ComboBox
$combo.Left = 10; $combo.Top = 74; $combo.Width = 150; $combo.DropDownStyle = "DropDownList"
[void]$combo.Items.AddRange(@("Small", "Medium", "Large")); $combo.SelectedIndex = 0
$btn = New-Object System.Windows.Forms.Button
$btn.Text = "Send"; $btn.Left = 10; $btn.Top = 110
$out = New-Object System.Windows.Forms.Label
$out.Left = 10; $out.Top = 150; $out.Width = 380; $out.Text = "nothing yet"
$btn.Add_Click({{
  $out.Text = "Hello " + $box.Text + " / " + $combo.SelectedItem + " / " + $chk.Checked
}})
$box.Add_KeyDown({{ if ($_.KeyCode -eq "Enter") {{ $out.Text = "Entered " + $box.Text }} }})
$f.Controls.AddRange(@($lbl, $box, $chk, $combo, $btn, $out))
[void]$f.ShowDialog()
"""


def _ref(text: str, wanted: str) -> str:
    line = next(line for line in text.splitlines() if wanted in line)
    start = line.rindex("[", 0, line.index(wanted))
    return line[start + 1 : line.index("]", start)]


@windows_only
@pytest.mark.skipif(bool(os.environ.get("CI")), reason="needs an interactive desktop")
def test_a_real_app_is_used_in_the_background(tmp_path):
    tag = str(os.getpid())
    script = tmp_path / "form.ps1"
    script.write_text(FORM.format(tag=tag), encoding="utf-8")
    app = subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        stdin=subprocess.DEVNULL,
    )
    import ctypes

    foreground = ctypes.WinDLL("user32").GetForegroundWindow
    from karox6.desktop import win

    async def approve(request: ApprovalRequest) -> bool:
        return True

    ctx = ToolContext(
        workspace=tmp_path,
        session_dir=tmp_path / "s",
        files=FileTracker(tmp_path),
        jobs=JobManager(),
        shell=detect_shell(),
        approve=approve,
    )
    tool = DesktopTool()
    title = f"KaroX Desktop Test {tag}"

    async def go() -> None:
        async def call(**args):
            return await tool.run(args, ctx)

        deadline = time.monotonic() + 30
        while title not in (await call(action="windows")).content:
            assert time.monotonic() < deadline, "the test form did not open"
            await asyncio.sleep(0.25)
        before = foreground()
        try:
            look = (await call(action="look", window=title)).content
            assert 'textbox "Your name"' in look
            assert '[e3] combobox = "Small"' in look or 'combobox = "Small"' in look
            typed = await call(action="type", ref=_ref(look, "textbox"), text="Ann")
            assert '~ [e1] textbox "Your name" = "Ann"' in typed.content
            checked = await call(action="click", ref=_ref(look, 'checkbox "I agree"'))
            assert 'checkbox "I agree" checked' in checked.content
            chosen = await call(action="select", ref=_ref(look, "combobox"), text="large")
            assert 'Chose "Large"' in chosen.content
            sent = await call(action="click", ref=_ref(look, 'button "Send"'))
            assert "Hello Ann / Large / True" in sent.content
            entered = await call(action="type", ref=_ref(look, "textbox"), text="Lee", submit=True)
            assert "Entered Lee" in entered.content
            shot = await call(action="screenshot")
            assert shot.meta["image_png"][:4] == b"\x89PNG"
            clicked = await call(action="click", x=60, y=160)  # the Send button
            assert "Hello Lee / Large / True" in clicked.content
            stale = await call(action="click", ref="e999")
            assert stale.is_error
            assert "look again" in stale.content
            now = foreground()
            # nothing was brought to the front (a window title says what was, if anything)
            assert now == before, (win.title_of(before), win.title_of(now))
            closed = await call(action="close")
            assert "is closed" in closed.content
        finally:
            await tool.close()
            if app.poll() is None:
                app.kill()

    asyncio.run(go())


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
    from karox6.tools.desktop import _nodes_at

    tool = DesktopTool()
    shop = Target(5, "Shop", "shop.exe", 10)
    buy = node("button", "Buy now", invoke=True)
    buy.rect = (100, 100, 200, 140)
    field = node("textbox", "Search", has_value=True)
    field.props[30008] = True  # it has the keyboard
    window = node("window", "Shop", field, buy)
    window.rect = (0, 0, 800, 600)
    shop.nodes = [window, field, buy]
    assert _nodes_at(shop.nodes, 150, 120) == [buy]
    assert _nodes_at(shop.nodes, 10, 10) == [window]
    price = node("text", "$25.00")  # a label inside the button: the button counts
    price.rect = (110, 110, 150, 130)
    assert _nodes_at([window, buy, price], 120, 120) == [price, buy]

    async def go() -> None:
        blocked = await tool._key_gate(shop, None, ctx)  # Enter may press the default button
        assert blocked is not None
        assert asked[-1].summary == 'press "Buy now" in "Shop"'
        tool._allowed.add((5, 10))
        other_app = Target(5, "Mail", "mail.exe", 11)  # the same handle, reused
        assert await tool._permission(other_app, ctx) is not None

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
        from karox6.tools.web import _local_allowed

        assert _local_allowed("https://example.com/", direct.ctx)
        assert _local_allowed((root / "page.html").as_uri(), direct.ctx)
        assert not _local_allowed(outside, direct.ctx)
        assert not _local_allowed("file://host/share/x.html", direct.ctx)
        refused = await browser._open({"url": "chrome://settings"}, direct.ctx)
        assert refused.is_error
        assert "http(s)" in refused.content

    asyncio.run(go())


def test_a_suspended_store_app_says_so_on_every_action(monkeypatch):
    tool = DesktopTool()
    target = Target(hwnd=1, title="Calc", app="ApplicationFrameHost.exe", pid=2)
    hint = "(Still only the frame: stop using this window.)"

    async def read(target, *, full=False):
        return 'Window: "Calc"', ['[e1] button "Close"', hint]

    monkeypatch.setattr(tool, "_read", read)
    target.lines = ['[e1] button "Close"', hint]
    target.header = 'Window: "Calc"'
    target.frame_since = time.monotonic() - 60  # long past a start-up
    said = asyncio.run(tool._show(target, "Pressed 7."))
    assert "No change in the window." in said
    assert hint in said
    target.frame_since = None  # an app that works: no repeated hint
    assert hint not in asyncio.run(tool._show(target, "Pressed 7."))


def test_actions_on_a_suspended_store_app_are_refused(monkeypatch, tmp_path):
    tool = DesktopTool()
    target = Target(hwnd=1, title="Calc", app="ApplicationFrameHost.exe", pid=2)
    target.frame_since = time.monotonic() - 60
    reads = []

    async def read(target, *, full=False):
        reads.append(target)
        return 'Window: "Calc"', []

    async def find(window):
        return target

    monkeypatch.setattr(tool, "_read", read)
    monkeypatch.setattr(tool, "_target", find)
    result = asyncio.run(tool._run({"action": "press", "key": "7", "window": "w1"}, None))
    assert result.is_error
    assert "suspended" in result.content
    assert reads  # it looked again first: the user may have brought the app back
