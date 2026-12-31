"""Keys, the mouse and steps on a real page."""

from __future__ import annotations

import asyncio
import json

import pytest

from karox6.browser.cdp import BrowserError
from karox6.tools.base import ApprovalRequest, ToolContext
from karox6.tools.browser import find_browser
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.shell import detect_shell
from karox6.tools.web import BrowserTool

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
