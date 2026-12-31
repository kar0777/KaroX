"""Steps, dialogs, tabs and scripts of real pages."""

from __future__ import annotations

import asyncio
import base64
import time
from typing import Any

import pytest
from tests.web_browser_kit import COUNT, call_browser, context, ref

from karox6.browser.keys import typed_events
from karox6.tools.base import ApprovalRequest, ToolContext, ToolResult
from karox6.tools.browser import MADE_EVENTS, find_browser
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.shell import detect_shell
from karox6.tools.web import BrowserTool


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
    ctx, asked = context(tmp_path)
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
            await call(action="click", ref=ref(page.content, 'button "Many"'))
            broke = await call(action="click", ref=ref(page.content, 'button "Break"'))
            assert "page errors: uncaught: TypeError" in broke.content
            again = await call(action="snapshot")
            assert "page errors" not in again.content
            # a second dialog right after the first is there to be answered
            two = await call(action="click", ref=ref(page.content, 'button "Two"'))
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

    call_browser(tmp_path, go, looked_at=(tmp_path / "count.html").as_uri())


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

    call_browser(tmp_path, go)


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
        gone = await call(action="click", ref=ref(page.content, 'button "More"'))
        assert gone.is_error
        assert 'button "Add"' in gone.content  # the page as it is, with refs to use

    call_browser(tmp_path, go)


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

    call_browser(tmp_path, go)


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

    call_browser(tmp_path, go)


def test_a_list_with_an_unknown_first_step_loads_no_page(monkeypatch, tmp_path):
    tool = BrowserTool(tmp_path / "chrome", tmp_path / "home")
    monkeypatch.setattr(tool.chrome, "tab", lambda: pytest.fail("the browser was started"))
    steps = [{"action": "test", "url": "https://example.invalid/"}]
    ready = asyncio.run(tool.files.ready({"action": "steps", "steps": steps}, context(tmp_path)[0]))
    assert ready == ""
