"""browser: the installed Chrome driven over CDP, pages read as text with refs."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from karox6.browser import ws
from karox6.browser.cdp import CDP, BrowserError, CDPError
from karox6.browser.chrome import Chrome
from karox6.browser.keys import key_events, typed_events
from karox6.browser.picture import jpeg_width
from karox6.browser.tab import Tab
from karox6.tools.base import ApprovalRequest, ToolContext, ToolResult
from karox6.tools.browser import MADE_EVENTS, find_browser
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


def _ref(text: str, wanted: str) -> str:
    line = next(line for line in text.splitlines() if wanted in line)
    at = line.index(wanted)
    start = line.rindex("[", 0, at)
    return line[start + 1 : line.index("]", start)]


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
                action="type", ref=_ref(text, 'textbox "Your name"'), text="Ann", submit=True
            )
            assert "~ " in typed.content
            assert 'value="Ann"' in typed.content
            assert "+ Hello Ann" in typed.content
            assert "Page:" not in typed.content  # same page: no header again
            checked = await call(action="click", ref=_ref(text, 'checkbox "I agree"'))
            assert 'checkbox "I agree" checked' in checked.content
            chosen = await call(action="select", ref=_ref(text, "select ="), text="large")
            assert 'select = "Large"' in chosen.content
            opened = await call(action="click", ref=_ref(text, 'clickable "Open details"'))
            assert 'clickable "Opened"' in opened.content
            inside = await call(action="click", ref=_ref(text, 'button "Inside"'))
            assert 'button "Pressed"' in inside.content
            asking = await call(action="click", ref=_ref(text, 'button "Delete"'))
            assert "confirm dialog" in asking.content
            assert "Delete all?" in asking.content
            blocked = await call(action="snapshot")
            assert blocked.is_error
            assert "dialog is open" in blocked.content
            answered = await call(action="dialog", accept=True)
            assert "+ deleted" in answered.content or "~ deleted" in answered.content
            broke = await call(action="click", ref=_ref(text, 'button "Break"'))
            assert "page errors: uncaught: TypeError" in broke.content
            paid = await call(action="click", ref=_ref(text, 'button "Buy now"'))
            assert paid.is_error
            assert paid.meta["blocked_rule"] == "browser-payment"
            assert asked
            assert asked[-1].rule == "browser-payment"
            assert "paid" not in (await call(action="js", code="out.textContent")).content
            found_lines = await call(action="snapshot", find="agree")
            assert found_lines.content.count("\n") == 1  # the header and one line
            shot = await call(action="screenshot")
            assert shot.meta["image_jpeg"][:2] == b"\xff\xd8"
            element = await call(action="screenshot", ref=_ref(text, 'button "Delete"'))
            assert element.meta["image_jpeg"][:2] == b"\xff\xd8"
            tabbed = await call(action="click", ref=_ref(text, 'link "New tab"'))
            assert "new tab opened" in tabbed.content
            assert "## Other page" in tabbed.content
            tabs = await call(action="tabs")
            assert "*2." in tabs.content
            back = await call(action="tab", index=1)
            assert "# Welcome" in back.content
            moved = await call(action="click", ref=_ref(text, 'link "Other"'))
            assert "## Other page" in moved.content
            assert "Page: Other" in moved.content
            returned = await call(action="back")
            assert "# Welcome" in returned.content
            (site / "cv.txt").write_text("me", encoding="utf-8")
            sent = await call(action="upload", ref=_ref(text, "Attach"), paths=["cv.txt"])
            assert sent.is_error
            assert sent.meta["blocked_rule"] == "browser-upload"
            assert "send cv.txt to" in asked[-1].summary
            # Enter in a field presses its form's button: "Place order" is asked about
            coupon = _ref(text, 'textbox "Coupon"')
            ordered = await call(action="type", ref=coupon, text="X1", submit=True)
            assert ordered.meta["blocked_rule"] == "browser-payment"
            assert "Place order" in asked[-1].summary
            await call(action="type", ref=coupon, text="X1")
            combo = await call(action="press", key="Control+Enter")
            assert combo.meta["blocked_rule"] == "browser-payment"
            tip = await call(action="click", ref=_ref(text, 'button "Tip"'))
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


PLAY = """<!doctype html><html><head><title>Play</title><style>
li {list-style: none; height: 40px; width: 200px; background: #ddd; margin: 4px}
#pad {width: 300px; height: 120px; background: #cde; touch-action: none}
#knob {width: 30px; height: 30px; background: #333; position: relative}
</style></head><body>
<ul id="a"><li draggable="true">One</li><li draggable="true">Two</li></ul>
<ul id="b"><li draggable="true">Three</li><li draggable="true">Four</li></ul>
<div id="pad"><div id="knob"></div></div>
<input id="field" aria-label="Cell"><p id="log">-</p><p id="keys">-</p>
<button onclick="log.textContent = 'paid'">Buy now</button>
<script>
let held = null;
addEventListener('dragstart', e => { held = e.target; e.dataTransfer.setData('text/plain', 'x'); });
addEventListener('dragover', e => { if (e.target.closest('li')) e.preventDefault(); });
addEventListener('drop', e => { e.preventDefault(); const to = e.target.closest('li');
  const r = to.getBoundingClientRect();
  to[e.clientY < r.top + r.height / 2 ? 'before' : 'after'](held);
  log.textContent = 'dropped ' + e.dataTransfer.getData('text/plain'); });
addEventListener('dragend', () => { log.textContent += ' ended'; });
let from = null;
knob.addEventListener('pointerdown', e => { from = e.clientX;
  knob.setPointerCapture(e.pointerId); });
knob.addEventListener('pointermove', e => { if (from !== null)
  knob.style.left = e.clientX - from + 'px'; });
knob.addEventListener('pointerup', e => {
  log.textContent = 'knob ' + knob.style.left; from = null; });
document.addEventListener('keydown', e => {
  if (document.activeElement === document.body) keys.textContent += e.key; });
field.addEventListener('blur', () => { log.textContent = 'saved ' + field.value; });
</script></body></html>"""


def test_real_input_drag_keys_and_steps(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "play.html").write_text(PLAY, encoding="utf-8")

    async def approve(request: ApprovalRequest) -> bool:
        return request.rule == "browser-js"

    ctx = ToolContext(
        workspace=tmp_path,
        session_dir=tmp_path / "session",
        files=FileTracker(tmp_path),
        jobs=JobManager(),
        shell=detect_shell(),
        approve=approve,
    )
    tool = BrowserTool(found, tmp_path / "home")
    order = "[a, b].map(l => [...l.children].map(e => e.textContent).join()).join(' | ')"

    async def go() -> None:
        async def call(**args):
            return await tool.run(args, ctx)

        async def js(code: str) -> str:
            return (await call(action="js", code=code)).content

        try:
            await call(action="open", url="play.html")
            moved = await call(action="drag", ref="#a li", to_ref="#b li", place="bottom")
            assert not moved.is_error, moved.content
            assert "Dragged" in moved.content
            assert "Two | Three,One,Four" in await js(order)
            assert "dropped x ended" in await js("log.textContent")
            slid = await call(action="drag", ref="#knob", to_ref="#pad", place="right")
            assert "started no drag and drop" in slid.content
            assert int((await js("parseInt(knob.style.left)")).split()[-1]) > 200
            # by position: the answer names what was there, and the payment check sees it
            await call(action="open", url="play.html")
            unseen = await call(action="drag", x=10, y=10, to_x=50, to_y=50)
            assert unseen.is_error
            assert unseen.meta["blocked_rule"] == "browser-payment"
            await call(action="screenshot")
            at = json.loads(
                (await js("(r => [r.x + 15, r.y + 15])(knob.getBoundingClientRect())")).split(
                    "Result: "
                )[1]
            )
            await call(action="drag", x=at[0], y=at[1], to_x=at[0] + 100, to_y=at[1])
            assert "knob 100px" in await js("log.textContent")
            # without a field the text is key presses the page itself hears
            await call(action="type", text="aB 1")
            assert "-aB 1" in await js("keys.textContent")
            assert (await call(action="drag", ref="#a li")).is_error
            assert "nothing on the page" in (await call(action="click", ref="#none")).content
            assert "not a valid CSS" in (await call(action="click", ref="p[")).content
            # a list of steps: real focus and blur, one result, stops where one fails
            done = await call(
                action="steps",
                steps=[
                    {"action": "type", "ref": "#field", "text": "7"},
                    {"action": "press", "key": "Tab"},
                    {"action": "js", "code": "log.textContent"},
                ],
            )
            assert not done.is_error, done.content
            assert "3. Result: saved 7" in done.content
            # a script that reloads the page: the next call finds the new one, all of it
            await call(action="js", code="window.old = 1; location.reload(); 1")
            assert "undefined complete" in await js("typeof window.old + ' ' + document.readyState")
            part = await call(
                action="steps",
                steps=[
                    {"action": "js", "code": "new KeyboardEvent('keydown').type"},
                    {"action": "click", "ref": "text=Buy now"},
                    {"action": "press", "key": "a"},
                ],
            )
            assert part.is_error
            assert "Stopped at step 2; 1 step(s)" in part.content
            assert part.content.count("not real input") == 1
            paid = await call(
                action="steps",
                steps=[
                    {"action": "js", "code": "1"},
                    {"action": "click", "ref": "body > button"},
                    {"action": "js", "code": "2"},
                ],
            )
            assert paid.meta["blocked_rule"] == "browser-payment"
            assert "paid" not in await js("log.textContent")
            await js("document.querySelector('button').focus()")
            spaced = await call(action="type", text=" ")
            assert spaced.meta["blocked_rule"] == "browser-payment"
            for bad in (None, [], [{"action": "steps"}], [{"ref": "e1"}], [{"action": "js"}] * 41):
                assert (await call(action="steps", steps=bad)).is_error
        finally:
            await tool.close()

    asyncio.run(go())


GATES = """<!doctype html><html><head><title>Gates</title><style>
.far {height: 560px} .box {width: 80px; height: 40px; background: #ccc}
</style></head><body>
<input id="first" aria-label="Note">
<button id="pay" onclick="log.textContent = 'paid'"><svg width="9" height="9"></svg>
  <span>now</span> Buy</button>
<button id="ask" onclick="log.textContent = confirm('Delete all?')">Delete</button>
<p id="log">-</p><p id="held">-</p>
<div class="box" id="top1" draggable="true">A</div><div class="far"></div>
<div class="box" id="low" draggable="true">B</div><div class="far"></div>
<div class="box" id="lowest">C</div>
<script>
addEventListener('mousemove', e => { held.textContent = 'buttons ' + e.buttons; });
addEventListener('dragstart', e => { held.textContent = 'dragging'; });
addEventListener('dragend', () => { held.textContent = 'ended'; });
addEventListener('dragover', e => e.preventDefault());
addEventListener('drop', e => { e.preventDefault(); log.textContent = 'on ' + e.target.id; });
</script></body></html>"""


def test_steps_keys_and_selectors_do_not_get_past_the_payment_check(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "gates.html").write_text(GATES, encoding="utf-8")

    async def approve(request: ApprovalRequest) -> bool:
        return request.rule == "browser-js"

    ctx = ToolContext(
        workspace=tmp_path,
        session_dir=tmp_path / "session",
        files=FileTracker(tmp_path),
        jobs=JobManager(),
        shell=detect_shell(),
        approve=approve,
    )
    tool = BrowserTool(found, tmp_path / "home")

    async def go() -> None:
        async def call(**args):
            return await tool.run(args, ctx)

        async def js(code: str) -> str:
            return (await call(action="js", code=code)).content

        try:
            await call(action="open", url="gates.html")
            tries = [
                {"action": "click", "ref": "#pay span"},
                {"action": "click", "ref": "#pay svg"},
                {"action": "type", "ref": "#pay span", "text": ""},
                {"action": "drag", "ref": "#pay span", "to_ref": "#pay span"},
            ]
            for one in tries:
                refused = await call(**one)
                assert refused.meta.get("blocked_rule") == "browser-payment", (one, refused.content)
            for text, submit in (("\t\n", False), ("\t ", False), ("", True)):
                await js("first.focus()" if text else "pay.focus()")
                refused = await call(action="type", text=text, submit=submit)
                assert refused.meta.get("blocked_rule") == "browser-payment", (text, submit)
            assert await js("log.textContent") == "Result: -"
            # a step's arguments are read like a call's own: "false" is not true
            done = await call(
                action="steps",
                steps=[
                    {"action": "click", "ref": "#ask"},
                    {"action": "dialog", "accept": "false"},
                    {"action": "js", "code": "log.textContent"},
                ],
            )
            assert "3. Result: false" in done.content, done.content
            wrong = await call(
                action="steps",
                steps=[{"action": "press", "key": "a"}, {"action": "drag", "place": "upper"}],
            )
            assert "step 2: " in wrong.content
            assert "no step was done" in wrong.content
        finally:
            await tool.close()

    asyncio.run(go())


def test_a_drag_scrolls_only_when_it_must_and_lets_go_after_an_error(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "gates.html").write_text(GATES, encoding="utf-8")

    async def approve(request: ApprovalRequest) -> bool:
        return True

    ctx = ToolContext(
        workspace=tmp_path,
        session_dir=tmp_path / "session",
        files=FileTracker(tmp_path),
        jobs=JobManager(),
        shell=detect_shell(),
        approve=approve,
    )
    tool = BrowserTool(found, tmp_path / "home")

    async def go() -> None:
        async def call(**args):
            return await tool.run(args, ctx)

        async def js(code: str) -> str:
            return (await call(action="js", code=code)).content

        try:
            await call(action="open", url="gates.html")
            # out of the view together at first: scrolled no more than needed
            down = await call(action="drag", ref="#top1", to_ref="#low")
            assert not down.is_error, down.content
            assert await js("log.textContent") == "Result: on low"
            far = await call(action="drag", ref="#top1", to_ref="#lowest")
            assert "in view together" in far.content
            # a position from a screenshot: the page must not move under it
            await js("scrollTo(0, 0)")
            await call(action="screenshot")
            mixed = await call(action="drag", ref="#low", to_x=60, to_y=60)
            assert "scroll first" in mixed.content
            assert await js("scrollY") == "Result: 0"
            # a drag that breaks half way does not leave the button pressed
            real = tool.chrome._unless_dialog
            for source, left in (("#held", "buttons 0"), ("#top1", "ended")):
                sent = 0

                async def breaks(tab, method, params):
                    nonlocal sent
                    sent += 1
                    if sent == 7:
                        raise BrowserError("lost")
                    await real(tab, method, params)

                monkeypatch.setattr(tool.chrome, "_unless_dialog", breaks)
                broken = await call(action="drag", ref=source, to_ref="#first")
                monkeypatch.setattr(tool.chrome, "_unless_dialog", real)
                assert broken.is_error
                if source == "#held":
                    await call(action="hover", ref="#ask")
                assert await js("held.textContent") == f"Result: {left}", source
        finally:
            await tool.close()

    asyncio.run(go())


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


def test_a_page_that_never_stands_still_is_not_waited_for(monkeypatch, tmp_path):
    """A clock on the page made every click and drag wait the full 8 s."""
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "in.html").write_text(
        "<p id=t></p><script>setInterval(() => t.textContent = performance.now(), 40)</script>",
        encoding="utf-8",
    )
    (tmp_path / "clock.html").write_text(
        "<p id=t></p><button onclick=\"setTimeout(() => out.textContent = 'done', 600)\">Go"
        "</button><p id=out></p><iframe src=in.html></iframe>"
        "<script>setInterval(() => t.textContent = performance.now(), 40)</script>",
        encoding="utf-8",
    )

    async def approve(request: ApprovalRequest) -> bool:
        return True

    ctx = ToolContext(
        workspace=tmp_path,
        session_dir=tmp_path / "session",
        files=FileTracker(tmp_path),
        jobs=JobManager(),
        shell=detect_shell(),
        approve=approve,
    )
    tool = BrowserTool(found, tmp_path / "home")

    async def go() -> None:
        try:
            await tool.run({"action": "open", "url": "clock.html"}, ctx)
            started = time.monotonic()
            clicked = await tool.run({"action": "click", "ref": "button"}, ctx)
            took = time.monotonic() - started
            assert not clicked.is_error, clicked.content
            assert "done" in clicked.content  # what the click set off is still waited for
            assert took < 5.0, took
            pause = "new Promise(r => setTimeout(r, 300))"
            for code, wanted in (
                (f"{pause}.then(() => 'waited')", "Result: waited"),
                (f"(async () => {{ await {pause}; return {{a: [1, 2]}} }})()", '"a": [1, 2]'),
                (f"await {pause}; 7", "Result: 7"),
                ("({b: 1})", '"b": 1'),
                ("0/0", "NaN"),
                ("(async () => { throw new Error('no such card') })()", "no such card"),
                ("Promise.reject('plain text')", "plain text"),
            ):
                got = (await tool.run({"action": "js", "code": code}, ctx)).content
                assert wanted in got, (code, got)
        finally:
            await tool.chrome.stop()

    asyncio.run(go())


def test_typed_characters_are_key_presses():
    press, release = typed_events("Q")
    assert (press["type"], press["text"], press["code"], press["modifiers"]) == (
        "keyDown",
        "Q",
        "KeyQ",
        8,
    )
    assert release["type"] == "keyUp"
    assert typed_events("\n")[0]["key"] == "Enter"
    assert typed_events("ж")[0]["text"] == "ж"


def test_checks_with_made_up_events_get_a_note():
    for code in ("el.dispatchEvent(new DragEvent('drop'))", "new window.KeyboardEvent('keydown')"):
        assert MADE_EVENTS.search(code)
    for code in (
        "f.dispatchEvent(new Event('input'))",
        "class MyMouseEventLog {}",
        "button.click()",
    ):
        assert not MADE_EVENTS.search(code)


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


def test_a_throwaway_profile_only_when_the_real_one_is_busy(tmp_path):
    from karox6.browser.launch import profile_busy

    assert not profile_busy(tmp_path)
    (tmp_path / "lockfile").write_text("")  # a stale lock left by a crash
    assert not profile_busy(tmp_path)


def test_open_knows_an_address_with_a_port_and_keeps_the_query_of_a_file(monkeypatch, tmp_path):
    (tmp_path / "app.html").write_text("<p>app", encoding="utf-8")
    ctx, _asked = _context(tmp_path)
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


def _context(workspace: Path) -> tuple[ToolContext, list[ApprovalRequest]]:
    asked: list[ApprovalRequest] = []

    async def approve(request: ApprovalRequest) -> bool:
        asked.append(request)
        return True

    return ToolContext(
        workspace=workspace,
        session_dir=workspace / "session",
        files=FileTracker(workspace),
        jobs=JobManager(),
        shell=detect_shell(),
        approve=approve,
    ), asked


TALL = """<!doctype html><title>Tall</title><body style="margin:0;height:3000px">
<button onclick="alert('Notice'); out.textContent = confirm('Proceed?')">Two</button>
<button onclick="for (let i = 0; i < 45; i++) console.warn('w' + i)">Many</button>
<button onclick="null.boom()">Break</button> <p id="out">-</p>
<button id="red" style="position:absolute;top:1900px;left:200px;width:300px;height:200px;
background:rgb(255,0,0);border:0"></button></body>"""

_MIDDLE = """(async () => { const im = new Image(); im.src = 'data:image/jpeg;base64,%s';
await im.decode(); const c = document.createElement('canvas'); c.width = c.height = 1;
const g = c.getContext('2d'); g.drawImage(im, -(im.width >> 1), -(im.height >> 1));
return [im.width, im.height, ...g.getImageData(0, 0, 1, 1).data].join(); })()"""


def test_dialogs_errors_pictures_and_tabs_of_a_real_page(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "tall.html").write_text(TALL, encoding="utf-8")
    ctx, asked = _context(tmp_path)
    tool = BrowserTool(found, tmp_path / "home")

    async def go() -> None:
        async def call(**args: Any) -> ToolResult:
            return await tool.run(args, ctx)

        try:
            page = await call(action="open", url="tall.html")
            # a picture of an element far down the page shows that element
            shot = await call(action="screenshot", ref="#red")
            data = base64.b64encode(shot.meta["image_jpeg"]).decode()
            seen = (await call(action="js", code=_MIDDLE % data)).content
            wide, high, red, green, blue, _ = map(int, seen.split(": ")[1].split(","))
            assert (wide, high) == (300, 200)
            assert red > 240, seen
            assert max(green, blue) < 20, seen
            # an error after more messages than are kept is still told
            await call(action="click", ref=_ref(page.content, 'button "Many"'))
            broke = await call(action="click", ref=_ref(page.content, 'button "Break"'))
            assert "page errors: uncaught: TypeError" in broke.content
            again = await call(action="snapshot")
            assert "page errors" not in again.content
            # a second dialog right after the first is there to be answered
            two = await call(action="click", ref=_ref(page.content, 'button "Two"'))
            assert "'Proceed?'" in two.content
            start = time.monotonic()
            pictured = await call(action="screenshot")
            assert "dialog is open" in pictured.content
            assert time.monotonic() - start < 3
            answered = await call(action="dialog", accept=True)
            assert "true" in answered.content
            # a script that opens a dialog does not wait for the answer
            start = time.monotonic()
            script = await call(action="js", code="confirm('Sure?')")
            assert "'Sure?'" in script.content
            assert time.monotonic() - start < 5
            await call(action="dialog", accept=False)
            # a tab KaroX did not open itself is known by its address
            other = tool.chrome.current
            await tool.chrome.new_tab("about:blank")
            tool.chrome.tabs.pop(other)
            await call(action="close_tab", index=2)
            asked.clear()
            tool.gates._js_allowed.clear()
            await call(action="js", code="1")
            assert "tall.html" in asked[0].summary
            closed = await call(action="close_tab", index=1)
            assert not closed.is_error, closed.content
        finally:
            await tool.close()

    asyncio.run(go())


COUNT = """<!doctype html><title>Count</title><body style="margin:0">
<button id="b" data-testid="more" style="position:absolute;left:0;top:0;width:200px;height:60px"
 onclick="n.textContent = +n.textContent + 1">More</button>
<button data-testid="low" style="position:absolute;left:0;top:1500px;width:200px;height:60px"
 onclick="n.textContent = 'low'">Low</button>
<p id="n" style="margin-top:80px">0</p><input id="text">
<script>const step = 1;</script><script src="part.js"></script></body>"""


def _call_browser(tmp_path: Path, go: Any, *, looked_at: str = "") -> None:
    """Runs ``go(call)`` with a browser tool on a folder with a small page."""
    found = find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "count.html").write_text(COUNT, encoding="utf-8")
    (tmp_path / "part.js").write_text("window.part = 'first'", encoding="utf-8")
    ctx, _asked = _context(tmp_path)
    tool = BrowserTool(found, tmp_path / "home", looked_at=lambda: looked_at)

    async def call(**args: Any) -> ToolResult:
        return await tool.run(args, ctx)

    async def main() -> None:
        try:
            await go(call)
        finally:
            await tool.close()

    asyncio.run(main())


def test_the_page_looked_at_is_opened_when_the_browser_has_none(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)

    async def go(call: Any) -> None:
        seen = await call(action="js", code="n.textContent")
        assert "Result: 0" in seen.content
        assert "count.html" in seen.content  # says which page it took
        await call(action="click", ref="#b")
        # known now: nothing more to say, and the page keeps its state
        again = await call(action="js", code="n.textContent")
        assert again.content == "Result: 1"

    _call_browser(tmp_path, go, looked_at=(tmp_path / "count.html").as_uri())


def test_without_any_page_the_browser_says_so(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)

    async def go(call: Any) -> None:
        for args in (
            {"action": "js", "code": "document.querySelector('#n').textContent"},
            {"action": "steps", "steps": [{"action": "snapshot"}]},
        ):
            nothing = await call(**args)
            assert nothing.is_error
            assert "no page is open" in nothing.content
        # an address beside another action is the page meant
        meant = await call(
            action="steps", url="count.html", steps=[{"action": "click", "ref": "#b"}]
        )
        assert not meant.is_error, meant.content
        kept = await call(action="js", url="count.html", code="n.textContent")
        assert kept.content == "Result: 1"  # open already: not loaded again

    _call_browser(tmp_path, go)


def test_a_page_changed_on_disk_is_loaded_again_before_it_is_checked(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)

    async def go(call: Any) -> None:
        page = await call(action="open", url="count.html")
        await call(action="click", ref="#b")
        assert (await call(action="js", code="n.textContent")).content == "Result: 1"
        (tmp_path / "part.js").write_text("window.part = 'second one'", encoding="utf-8")
        fresh = await call(action="js", code="part + n.textContent")
        assert "Result: second one0" in fresh.content
        assert "part.js changed" in fresh.content
        assert (await call(action="js", code="part")).content == "Result: second one"
        (tmp_path / "part.js").write_text("window.part = 'third'", encoding="utf-8")
        broke = await call(action="js", code="part.nothing.here")
        assert broke.is_error
        assert "part.js changed" in broke.content
        (tmp_path / "count.html").write_text(COUNT.replace(">More<", ">Add<"), encoding="utf-8")
        gone = await call(action="click", ref=_ref(page.content, 'button "More"'))
        assert gone.is_error
        assert 'button "Add"' in gone.content  # the page as it is, with refs to use

    _call_browser(tmp_path, go)


def test_a_point_needs_no_screenshot_first(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)

    async def go(call: Any) -> None:
        count = {"action": "js", "code": "n.textContent"}
        await call(action="open", url="count.html")
        hit = await call(action="click", x=100, y=30)
        assert not hit.is_error, hit.content
        assert (await call(**count)).content == "Result: 1"
        # below the window: a place of the whole page's picture
        await call(action="screenshot", full=True)
        low = await call(action="click", x=100, y=1530)
        assert not low.is_error, low.content
        assert (await call(**count)).content == "Result: low"
        await call(action="screenshot")
        outside = await call(action="click", x=100, y=5000)
        assert outside.is_error
        assert "outside" in outside.content
        await call(action="screenshot", ref="#b")
        unknown = await call(action="click", x=10, y=10)
        assert unknown.is_error
        assert "one element" in unknown.content
        dragged = await call(action="steps", steps=[
            {"action": "reload"},
            {"action": "screenshot"},
            {"action": "drag", "from_x": 10, "from_y": 10, "to_x": 50, "to_y": 20},
            {"action": "key", "key": " "},
        ])  # fmt: skip
        assert not dragged.is_error, dragged.content

    _call_browser(tmp_path, go)


def test_scripts_run_the_way_models_write_them(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)

    async def go(call: Any) -> None:
        async def js(code: str) -> str:
            return (await call(action="js", code=code)).content

        await call(action="open", url="count.html")
        assert await js("const a = 2; return a + 1;") == "Result: 3"
        assert await js("await 0; return {a: [1]}") == 'Result: {"a": [1]}'
        assert await js("const step = 5; step * 2") == "Result: 10"  # the page has a `step`
        wrong = await js("return n.nothing.here;")
        assert "TypeError" in wrong
        left = await call(action="js", code="(async () => { location.reload(); return 1 })()")
        assert not left.is_error, left.content
        await call(action="click", ref="more")  # a data-testid or an id is a name too
        await call(action="click", ref="b")
        assert await js("n.textContent") == "Result: 2"
        await call(action="snapshot")
        bracketed = await call(action="click", ref="[e1]")
        assert not bracketed.is_error, bracketed.content

    _call_browser(tmp_path, go)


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
        assert [a.rule for a in asked][-1] == "browser-payment"

    ctx, asked = _context(tmp_path)
    monkeypatch.setitem(globals(), "_context", lambda _workspace: (ctx, asked))
    _call_browser(tmp_path, go)


def test_every_way_to_press_a_button_in_a_foreign_frame_asks_once(tmp_path):
    class Chrome:
        async def call(self, _tab: Any, _script: str) -> str:
            return "frame https://other.test/x"

        async def nothing(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        send = settle = nothing
        input = SimpleNamespace(type_key=nothing, key=nothing)

    ctx, asked = _context(tmp_path)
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


def test_a_list_with_an_unknown_first_step_loads_no_page(monkeypatch, tmp_path):
    tool = BrowserTool(tmp_path / "chrome", tmp_path / "home")
    monkeypatch.setattr(tool.chrome, "tab", lambda: pytest.fail("the browser was started"))
    steps = [{"action": "test", "url": "https://example.invalid/"}]
    ready = asyncio.run(
        tool.files.ready({"action": "steps", "steps": steps}, _context(tmp_path)[0])
    )
    assert ready == ""
