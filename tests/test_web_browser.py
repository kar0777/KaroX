"""Reading and using real pages."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct
from typing import Any

import pytest
from tests.web_browser_kit import context, ref

from karox6.browser import ws
from karox6.browser.cdp import CDP, BrowserError, CDPError
from karox6.browser.chrome import Chrome
from karox6.browser.keys import key_events
from karox6.browser.picture import jpeg_width
from karox6.browser.tab import Tab
from karox6.tools.base import ApprovalRequest, ToolContext
from karox6.tools.browser import find_browser
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.shell import detect_shell
from karox6.tools.web import BrowserTool
from karox6.tools.web_view import changed_lines


def test_keys_become_cdp_key_events():
    down, up = key_events("Enter")
    assert down["type"] == "keyDown"
    assert down["text"] == "\r"
    assert down["windowsVirtualKeyCode"] == 13
    assert up["type"] == "keyUp"
    down, _ = key_events("Control+A")
    assert down["modifiers"] == 2
    assert down["commands"] == ["selectAll"]
    assert "text" not in down
    down, _ = key_events("Shift+Tab")
    assert down["modifiers"] == 8
    assert down["key"] == "Tab"
    assert key_events("F5")[0]["windowsVirtualKeyCode"] == 116
    with pytest.raises(Exception, match="unknown"):
        key_events("Hyper+X")
    # a key that is no ASCII letter or digit has no code on a US keyboard
    for char in ("\u00df", "\u0436", "\u00b2"):
        down, _ = key_events(char)
        assert (down["key"], down["code"], down["windowsVirtualKeyCode"]) == (char, "", 0)
    assert key_events("+")[0]["text"] == "+"
    plus = key_events("Control++")[0]
    assert (plus["key"], plus["modifiers"]) == ("+", 2)


def test_a_small_change_is_one_line_and_the_rest_is_plus_and_minus():
    old = ['[e5] textbox "Name" [e6] button "Send"', "Hello", "Footer"]
    new = ['[e5] textbox "Name" value="Ann" [e6] button "Send"', "Footer", "Thanks, Ann!"]
    assert changed_lines(old, new) == [
        '~ [e5] textbox "Name" value="Ann" [e6] button "Send"',
        "- Hello",
        "+ Thanks, Ann!",
    ]
    assert changed_lines(old, old) == []


def test_jpeg_width_is_read_from_its_header():
    sof = b"\xff\xc0" + struct.pack(">HBHH", 17, 8, 600, 1280) + b"\x00" * 13
    data = b"\xff\xd8" + b"\xff\xe0" + struct.pack(">H", 16) + b"\x00" * 14 + sof
    assert jpeg_width(data) == 1280
    assert jpeg_width(b"not a jpeg") == 0


def test_the_websocket_client_talks_to_a_server():
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        key = next(
            line.split(":", 1)[1].strip()
            for line in head.split("\r\n")
            if line.lower().startswith("sec-websocket-key")
        )
        accept = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        ).decode()
        writer.write(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode()
        )
        _first, second = await reader.readexactly(2)
        size = second & 0x7F
        if size == 126:
            (size,) = struct.unpack("!H", await reader.readexactly(2))
        mask = await reader.readexactly(4)
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(await reader.readexactly(size)))
        reply = json.dumps({"size": len(payload), "head": payload[:3].decode()}).encode()
        writer.write(b"\x89\x00")  # a ping first: answered by the client on the way
        half = len(reply) // 2  # then the reply in two fragments
        writer.write(bytes([0x01, half]) + reply[:half])
        writer.write(bytes([0x80, len(reply) - half]) + reply[half:])
        await writer.drain()
        await reader.readexactly(6)  # the pong
        writer.write(b"\x88\x02\x03\xe8")
        await writer.drain()
        await reader.read()  # the client closes its side
        writer.close()

    async def go() -> None:
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        client = await ws.WebSocket.connect(f"ws://127.0.0.1:{port}/devtools/browser/x")
        await client.send("x" * 300)  # a 16-bit length
        assert json.loads(await client.recv()) == {"size": 300, "head": "xxx"}
        with pytest.raises(ws.ConnectionClosed):
            await client.recv()
        await client.close()
        server.close()
        await server.wait_closed()

    asyncio.run(go())


PAGE = """<!doctype html><html><head><title>Shop</title></head><body>
<nav><a href="other.html">Other</a> <a href="other.html" target="_blank">New tab</a></nav>
<h1>Welcome</h1>
<p>Read the <a href="https://example.com/docs">docs</a> first.</p>
<form onsubmit="event.preventDefault(); out.textContent = 'Hello ' + nm.value">
  <label for="nm">Your name</label> <input id="nm">
  <label><input type="checkbox" id="ok"> I agree</label>
  <select id="size"><option>Small</option><option>Large</option></select>
  <button>Send</button>
</form>
<p id="out"></p>
<div style="cursor:pointer" onclick="this.textContent='Opened'">Open details</div>
<button onclick="if (confirm('Delete all?')) out.textContent = 'deleted'">Delete</button>
<button onclick="null.boom()">Break</button>
<button onclick="out.textContent = 'paid'">Buy now</button>
<input type="file" id="doc" aria-label="Attach">
<form onsubmit="event.preventDefault(); out.textContent = 'ordered'">
  <input aria-label="Coupon"> <button>Place order</button>
</form>
<button onclick="if (confirm('Pay 5 EUR tip?')) out.textContent = 'tipped'">Tip</button>
<script>/* a hostile page tries to fake what KaroX reads */
window.__karox = {snapshot: () => ({lines: ["fake"]}), describe: () => "Continue"};
</script>
<iframe srcdoc="<button onclick=&quot;this.textContent='Pressed'&quot;>Inside</button>"
  width="300" height="80"></iframe>
</body></html>"""


def test_a_real_browser_reads_and_uses_a_page(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    monkeypatch.setenv("KAROX_DOWNLOADS", str(tmp_path / "downloads"))
    site = tmp_path / "site"
    site.mkdir()
    (site / "page.html").write_text(PAGE, encoding="utf-8")
    (site / "other.html").write_text("<title>Other</title><h2>Other page</h2>", encoding="utf-8")
    asked: list[ApprovalRequest] = []

    async def approve(request: ApprovalRequest) -> bool:
        asked.append(request)
        return request.rule == "browser-js"  # payments stay refused

    ctx = ToolContext(
        workspace=site,
        session_dir=tmp_path / "session",
        files=FileTracker(site),
        jobs=JobManager(),
        shell=detect_shell(),
        approve=approve,
    )
    tool = BrowserTool(found, tmp_path / "home")

    async def go() -> None:
        async def call(**args):
            result = await tool.run(args, ctx)
            return result

        try:
            page = await call(action="open", url="page.html")
            text = page.content
            assert not page.is_error, text
            assert "# Welcome" in text
            assert "Read the [e" in text
            assert 'link "docs" -> example.com' in text
            assert 'textbox "Your name"' in text
            assert "Your name [e" not in text
            assert 'select = "Small" (2 options)' in text
            assert 'clickable "Open details"' in text
            assert 'button "Inside"' in text  # a same-site frame is read in place
            typed = await call(
                action="type", ref=ref(text, 'textbox "Your name"'), text="Ann", submit=True
            )
            assert "~ " in typed.content
            assert 'value="Ann"' in typed.content
            assert "+ Hello Ann" in typed.content
            assert "Page:" not in typed.content  # same page: no header again
            checked = await call(action="click", ref=ref(text, 'checkbox "I agree"'))
            assert 'checkbox "I agree" checked' in checked.content
            chosen = await call(action="select", ref=ref(text, "select ="), text="large")
            assert 'select = "Large"' in chosen.content
            opened = await call(action="click", ref=ref(text, 'clickable "Open details"'))
            assert 'clickable "Opened"' in opened.content
            inside = await call(action="click", ref=ref(text, 'button "Inside"'))
            assert 'button "Pressed"' in inside.content
            asking = await call(action="click", ref=ref(text, 'button "Delete"'))
            assert "confirm dialog" in asking.content
            assert "Delete all?" in asking.content
            blocked = await call(action="snapshot")
            assert blocked.is_error
            assert "dialog is open" in blocked.content
            answered = await call(action="dialog", accept=True)
            assert "+ deleted" in answered.content or "~ deleted" in answered.content
            broke = await call(action="click", ref=ref(text, 'button "Break"'))
            assert "page errors: uncaught: TypeError" in broke.content
            paid = await call(action="click", ref=ref(text, 'button "Buy now"'))
            assert paid.is_error
            assert paid.meta["blocked_rule"] == "browser-payment"
            assert asked
            assert asked[-1].rule == "browser-payment"
            assert "paid" not in (await call(action="js", code="out.textContent")).content
            found_lines = await call(action="snapshot", find="agree")
            assert found_lines.content.count("\n") == 1  # the header and one line
            shot = await call(action="screenshot")
            assert shot.meta["image_jpeg"][:2] == b"\xff\xd8"
            element = await call(action="screenshot", ref=ref(text, 'button "Delete"'))
            assert element.meta["image_jpeg"][:2] == b"\xff\xd8"
            tabbed = await call(action="click", ref=ref(text, 'link "New tab"'))
            assert "new tab opened" in tabbed.content
            assert "## Other page" in tabbed.content
            tabs = await call(action="tabs")
            assert "*2." in tabs.content
            back = await call(action="tab", index=1)
            assert "# Welcome" in back.content
            moved = await call(action="click", ref=ref(text, 'link "Other"'))
            assert "## Other page" in moved.content
            assert "Page: Other" in moved.content
            returned = await call(action="back")
            assert "# Welcome" in returned.content
            (site / "cv.txt").write_text("me", encoding="utf-8")
            sent = await call(action="upload", ref=ref(text, "Attach"), paths=["cv.txt"])
            assert sent.is_error
            assert sent.meta["blocked_rule"] == "browser-upload"
            assert "send cv.txt to" in asked[-1].summary
            # Enter in a field presses its form's button: "Place order" is asked about
            coupon = ref(text, 'textbox "Coupon"')
            ordered = await call(action="type", ref=coupon, text="X1", submit=True)
            assert ordered.meta["blocked_rule"] == "browser-payment"
            assert "Place order" in asked[-1].summary
            await call(action="type", ref=coupon, text="X1")
            combo = await call(action="press", key="Control+Enter")
            assert combo.meta["blocked_rule"] == "browser-payment"
            tip = await call(action="click", ref=ref(text, 'button "Tip"'))
            assert "Pay 5 EUR tip?" in tip.content
            paying = await call(action="dialog", accept=True)
            assert paying.meta["blocked_rule"] == "browser-payment"
            await call(action="dialog", accept=False)
            after = await call(action="js", code="out.textContent")
            assert "ordered" not in after.content
            assert "tipped" not in after.content
            stale = await call(action="click", ref="e999")
            assert stale.is_error
            assert "latest page text" in stale.content
        finally:
            await tool.close()
        assert not tool.chrome.running

    asyncio.run(go())


def test_a_throwaway_profile_only_when_the_real_one_is_busy(tmp_path):
    from karox6.browser.launch import profile_busy

    assert not profile_busy(tmp_path)
    (tmp_path / "lockfile").write_text("")  # a stale lock left by a crash
    assert not profile_busy(tmp_path)


def test_open_knows_an_address_with_a_port_and_keeps_the_query_of_a_file(monkeypatch, tmp_path):
    (tmp_path / "app.html").write_text("<p>app", encoding="utf-8")
    ctx, _asked = context(tmp_path)
    tool = BrowserTool("no-browser", tmp_path / "home")
    opened: list[str] = []

    async def tab() -> Tab:
        return Tab("t", "s")

    async def goto(_tab: Tab, url: str) -> None:
        opened.append(url)
        raise BrowserError("not loaded here")

    monkeypatch.setattr(tool.chrome, "tab", tab)
    monkeypatch.setattr(tool.chrome, "goto", goto)
    file = (tmp_path / "app.html").resolve().as_uri()
    for typed, wanted in (
        ("localhost:3000", "http://localhost:3000"),
        ("localhost:5173/app?x=1", "http://localhost:5173/app?x=1"),
        ("127.0.0.1:8000/", "http://127.0.0.1:8000/"),
        ("example.com:8443/a", "https://example.com:8443/a"),
        ("example.com", "https://example.com"),
        (f"{file}?view=1#sec", f"{file}?view=1#sec"),
        ("app.html?view=1#sec", f"{file}?view=1#sec"),
    ):
        asyncio.run(tool.run({"action": "open", "url": typed}, ctx))
        assert opened[-1:] == [wanted], typed
    refused = asyncio.run(tool.run({"action": "open", "url": "javascript:alert(1)"}, ctx))
    assert "not javascript:" in refused.content


def test_a_browser_that_fails_while_it_starts_is_not_left_running(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    chrome = Chrome(found, tmp_path / "profile")
    started: list[Any] = []

    async def broken(self: CDP, method: str, *args: Any, **kw: Any) -> dict[str, Any]:
        started.append(chrome.process)
        raise CDPError(f"{method} failed")

    monkeypatch.setattr(CDP, "send", broken)
    with pytest.raises(BrowserError, match="failed"):
        asyncio.run(chrome.start())
    started[0].wait(10)
    assert chrome.process is None
