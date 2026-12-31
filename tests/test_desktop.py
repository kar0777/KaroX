"""Reading and using windows of other programs."""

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
from tests.desktop_kit import node, windows_only

import karox6
from karox6.desktop import uia_ids
from karox6.tools.base import ApprovalRequest, ToolContext
from karox6.tools.desktop import DesktopTool
from karox6.tools.desktop_view import Target, _text_lines, render
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.shell import detect_shell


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
    lines = render(form(), target, full=False)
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
    again = render(form(), target, full=False)  # new objects, same controls
    assert again == lines  # refs stay the same between reads


def test_terminal_text_shows_its_last_lines():
    rows = _text_lines(
        "one   \r\n\r\n\r\ntwo\n" + "\n".join(f"l{i}" for i in range(200)), full=False
    )
    assert rows[-1] == "l199"
    assert len(rows) == 80
    assert _text_lines("a  \n\n\n\nb\n\n", full=True) == ["a", "", "b"]
    target = Target(1, "Term", "wt.exe", 1)
    lines = render(
        node("window", "Term", node("text", "Terminal", text="$ ls\nfile")), target, full=False
    )
    assert lines == ['text "Terminal":', "  $ ls", "  file"]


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
    from karox6.desktop import uia_nodes

    props = uia_nodes.clean(
        {
            uia_ids.HAS_TOGGLE: False,
            uia_ids.TOGGLE_STATE: 2,
            uia_ids.HAS_VALUE: True,
            uia_ids.VALUE: "x",
        }
    )
    assert props[uia_ids.TOGGLE_STATE] is None  # UIA's default "indeterminate", not a state
    assert props[uia_ids.VALUE] == "x"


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
            # the app was not brought to the front (the user may have gone to another window)
            assert now == before or win.title_of(now) != title
            closed = await call(action="close")
            assert "is closed" in closed.content
        finally:
            await tool.close()
            if app.poll() is None:
                app.kill()

    asyncio.run(go())


@windows_only
def test_a_suspended_store_app_says_so_on_every_action(monkeypatch):
    tool = DesktopTool()
    target = Target(hwnd=1, title="Calc", app="ApplicationFrameHost.exe", pid=2)
    hint = "(Still only the frame: stop using this window.)"

    async def read(target, *, full=False):
        return 'Window: "Calc"', ['[e1] button "Close"', hint]

    monkeypatch.setattr(tool.reader, "read", read)
    target.lines = ['[e1] button "Close"', hint]
    target.header = 'Window: "Calc"'
    target.frame_since = time.monotonic() - 60  # long past a start-up
    said = asyncio.run(tool.reader.show(target, "Pressed 7."))
    assert "No change in the window." in said
    assert hint in said
    target.frame_since = None  # an app that works: no repeated hint
    assert hint not in asyncio.run(tool.reader.show(target, "Pressed 7."))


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

    monkeypatch.setattr(tool.reader, "read", read)
    monkeypatch.setattr(tool.windows, "target", find)
    result = asyncio.run(tool._run({"action": "press", "key": "7", "window": "w1"}, None))
    assert result.is_error
    assert "suspended" in result.content
    assert reads  # it looked again first: the user may have brought the app back


def test_a_click_in_a_row_hits_the_button_in_it():
    from karox6.tools.desktop_view import nodes_at

    row = node("listitem", "Report")
    row.props[30036] = True
    row.rect = (0, 0, 800, 40)
    delete = node("button", "Delete", invoke=True)
    delete.rect = (700, 5, 750, 35)
    label = node("text", "Delete")
    label.rect = (705, 10, 745, 30)
    assert nodes_at([row, delete, label], 720, 20) == [label, delete, row]


@windows_only
def test_an_action_that_closes_the_window_is_no_error(monkeypatch):
    from karox6.desktop import win
    from karox6.tools.desktop_view import DesktopError

    tool = DesktopTool()
    target = Target(9, "Save as", "app.exe", 1)
    tool.windows.targets[9], tool.windows.current = target, 9

    async def on(work, *args):
        return work(*args)

    async def read(target, *, full=False):
        raise DesktopError("the window did not answer UI Automation (0x80040201)")

    monkeypatch.setattr(tool, "_on", on)
    monkeypatch.setattr(tool.reader, "read", read)
    monkeypatch.setattr(win, "alive", lambda hwnd: False)
    said = asyncio.run(tool.reader.show(target, "Clicked e1."))
    assert said == 'Clicked e1.\nThe window "Save as" is closed.'
    assert tool.windows.targets == {}
    assert tool.windows.current is None
    monkeypatch.setattr(win, "alive", lambda hwnd: True)
    with pytest.raises(DesktopError):
        asyncio.run(tool.reader.show(target, "Clicked e1."))


@windows_only
def test_letters_and_plus_are_keys_on_every_keyboard_layout(monkeypatch):
    from karox6.desktop import win

    russian = SimpleNamespace(VkKeyScanW=lambda key: -1)
    monkeypatch.setattr(win, "_api", lambda: (russian, None))
    assert win.key_codes("Control+S") == ([0x11], ord("S"))
    assert win.key_codes("a") == ([], ord("A"))
    assert win.key_codes("7") == ([], ord("7"))
    assert win.key_codes("+") == ([], 0x6B)
    assert win.key_codes("Control++") == ([0x11], 0x6B)


@windows_only
def test_text_with_emoji_keeps_its_end():
    from karox6.desktop import com

    for text in ("Hello \U0001f600!", "plain", ""):
        assert com.take_bstr(com.bstr(text)) == text


@windows_only
def test_a_child_window_is_looked_up_in_its_parents_scale(monkeypatch):
    from karox6.desktop import win

    state = {"context": "physical", "looked": []}

    def set_context(context):
        old, state["context"] = state["context"], context
        return old

    user32 = SimpleNamespace(
        GetWindowDpiAwarenessContext=lambda hwnd: "scaled",
        SetThreadDpiAwarenessContext=set_context,
        PhysicalToLogicalPointForPerMonitorDPI=lambda hwnd, point: True,
        ScreenToClient=lambda hwnd, point: True,
        ChildWindowFromPointEx=lambda hwnd, point, flags: state["looked"].append(state["context"]),
    )
    monkeypatch.setattr(win, "_api", lambda: (user32, None))
    assert win.child_at(3, 30, 40) == (3, 30, 40)
    assert state == {"context": "physical", "looked": ["scaled"]}


@windows_only
def test_closing_does_not_wait_for_a_stuck_window(monkeypatch):
    import threading

    from karox6.desktop import uia

    monkeypatch.setattr(uia, "CLOSE_TIMEOUT_S", 0.2)
    tool = DesktopTool()
    auto = tool._auto = uia.Automation()
    free = threading.Event()
    auto._pool.submit(free.wait, 20)
    tool.windows.targets[1] = Target(1, "Stuck", "x.exe", 1)
    tool.windows.targets[1].nodes = [SimpleNamespace(element=SimpleNamespace(release=lambda: None))]
    began = time.monotonic()
    threading.Timer(5, free.set).start()
    asyncio.run(tool.close())
    took = time.monotonic() - began
    free.set()
    assert took < 3
