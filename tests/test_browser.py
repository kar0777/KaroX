"""page_screenshot: a headless browser picture of a web page, with its console."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import zlib
from pathlib import Path

import pytest

from karox6.tools import browser
from karox6.tools.base import ToolContext
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.shell import detect_shell


def _ctx(ws: Path) -> ToolContext:
    return ToolContext(
        workspace=ws,
        session_dir=ws / ".s",
        files=FileTracker(ws),
        jobs=JobManager(),
        shell=detect_shell(),
    )


def test_console_lines_come_from_the_browser_log():
    log = (
        '[1:2:1128/091525.782:INFO:CONSOLE:5] "boom", source: file:///C:/x/page.html (5)\n'
        "[1:2:1128/091525.790:WARNING:gpu_init.cc(1)] unrelated\n"
        '[1:2:1128/091525.799:INFO:CONSOLE(12)] "Uncaught ReferenceError: f is not defined",'
        " source: http://localhost:5173/main.js (12)\n"
        '[1:2:1128/091525.801:INFO:CONSOLE:7] "said ", source: x then\r\n'
        '  at f (page.html:7)", source: file:///C:/x/page.html (7)\r\n'
    )
    assert browser.console_lines(log) == [
        "boom  [page.html (5)]",
        "Uncaught ReferenceError: f is not defined  [main.js (12)]",
        'said ", source: x then | at f (page.html:7)  [page.html (7)]',
    ]


def test_the_browser_comes_from_the_setting_or_is_off(monkeypatch, tmp_path):
    monkeypatch.setenv("KAROX_BROWSER", "0")
    assert browser.find_browser() is None
    fake = tmp_path / "chrome.exe"
    fake.write_text("")
    monkeypatch.setenv("KAROX_BROWSER", str(fake))
    assert browser.find_browser() == str(fake)
    from karox6.tools.registry import build_tools

    names = [t.name for t in build_tools(detect_shell())]
    assert "page_screenshot" in names
    monkeypatch.setenv("KAROX_BROWSER", "0")
    assert "page_screenshot" not in [t.name for t in build_tools(detect_shell())]


def test_bad_targets_are_refused(tmp_path):
    tool = browser.PageScreenshotTool("unused")
    missing = asyncio.run(tool.run({"target": "nope.html"}, _ctx(tmp_path)))
    assert missing.is_error
    assert "not a file" in missing.content
    assert asyncio.run(tool.run({"target": " "}, _ctx(tmp_path))).is_error


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined,unused-ignore]
        handle = kernel32.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | QUERY
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT: running
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _spawner(tmp_path: Path, wait: bool) -> list[str]:
    """A stand-in browser that starts a long-lived child and records its pid."""
    pid_file = tmp_path / "child.pid"
    code = (
        "import subprocess, sys, time\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(c.pid))\n" + ("c.wait()\n" if wait else "")
    )
    return [sys.executable, "-c", code]


def _child_pid(tmp_path: Path) -> int:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        text = (tmp_path / "child.pid").read_text() if (tmp_path / "child.pid").exists() else ""
        if text.strip():
            return int(text)
        time.sleep(0.05)
    raise AssertionError("the child never started")


def test_a_browser_that_hangs_is_killed_with_its_children(monkeypatch, tmp_path):
    for limit in (2.0, 25.0):  # a busy computer may not start it within the first
        monkeypatch.setattr(browser, "TIME_LIMIT_S", limit)
        began = time.monotonic()
        code, _ = asyncio.run(browser._run(_spawner(tmp_path, wait=True), tmp_path))
        assert code is None
        assert time.monotonic() - began < limit + 28
        if (tmp_path / "child.pid").exists():
            break
    pid = _child_pid(tmp_path)
    deadline = time.monotonic() + 5
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(pid)


def test_a_child_that_outlives_the_browser_is_killed_too(tmp_path):
    code, _ = asyncio.run(browser._run(_spawner(tmp_path, wait=False), tmp_path))
    assert code == 0
    pid = _child_pid(tmp_path)
    deadline = time.monotonic() + 5
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(pid)


def _own_temp(monkeypatch, tmp_path) -> Path:
    """A temp folder of the test's own: other tests take pictures at the same time."""
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def _leftovers(folder: Path) -> list[str]:
    return [p.name for p in folder.glob("karox-shot-*")]


def test_a_real_page_is_captured_with_its_console(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    page = tmp_path / "page.html"
    page.write_text(
        "<body style='background:#f00;margin:0'><script>"
        "console.log('hello from the page' + location.search); missingFunction();"
        "</script></body>",
        encoding="utf-8",
    )
    temp = _own_temp(monkeypatch, tmp_path)
    tool = browser.PageScreenshotTool(found)
    result = asyncio.run(
        tool.run(
            {"target": "page.html?view=top", "width": 320, "height": 240, "wait_ms": 200},
            _ctx(tmp_path),
        )
    )
    assert not result.is_error, result.content
    png = result.meta["image_png"]
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert "hello from the page?view=top" in result.content
    assert "missingFunction is not defined" in result.content
    assert "320x240" in result.content
    assert _leftovers(temp) == []  # the throwaway profile is gone


def test_a_script_runs_in_the_page_and_its_copy_is_removed(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    site = tmp_path / "site"
    site.mkdir()
    (site / "app.js").write_text("window.debug = { answer: 42 };", encoding="utf-8")
    (site / "index.html").write_text(
        "<body><script type='module' src='./app.js'></script></body>", encoding="utf-8"
    )
    tool = browser.PageScreenshotTool(found)
    script = "console.log('answer=' + window.debug.answer); null.boom;"
    args = {"target": "site/index.html", "script": script, "wait_ms": 200}
    result = asyncio.run(tool.run(args, _ctx(tmp_path)))
    assert not result.is_error, result.content
    assert "answer=42" in result.content  # after the page's own module, relative import kept
    assert "Cannot read properties of null" in result.content  # an uncaught error
    assert ".karox-shot-" not in result.content  # sources name the real page
    assert sorted(p.name for p in site.iterdir()) == ["app.js", "index.html"]
    url = asyncio.run(tool.run({"target": "http://localhost:1/", "script": "1"}, _ctx(tmp_path)))
    assert url.is_error


def test_a_script_may_import_and_the_page_bytes_stay_as_they_are(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "mod.js").write_text("export const x = 7;", encoding="utf-8")
    page = "<html><body><!-- </body> in a comment --><p>Привет</p></body></html>"
    (tmp_path / "p.html").write_bytes(page.encode("cp1251"))  # not UTF-8
    copy = browser._with_script((tmp_path / "p.html").read_bytes(), "1")
    assert copy.startswith(page.encode("cp1251"))  # untouched, the script after it
    tool = browser.PageScreenshotTool(found)
    script = "import { x } from './mod.js'; console.log('x=' + x);"
    result = asyncio.run(tool.run({"target": "p.html", "script": script}, _ctx(tmp_path)))
    assert "x=7" in result.content, result.content


def test_a_script_that_reloads_the_page_runs_once(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "p.html").write_text(
        "<body><script>console.log('load; kept=' + localStorage.kept)</script></body>",
        encoding="utf-8",
    )
    tool = browser.PageScreenshotTool(found)
    for go in ("location.reload()", "location.href = location.href"):
        script = f"console.log('ran \u0436 </script>'); localStorage.kept = 'yes'; {go};"
        args = {"target": "p.html", "script": script, "wait_ms": 300}
        started = time.monotonic()
        result = asyncio.run(tool.run(args, _ctx(tmp_path)))
        assert not result.is_error, result.content
        assert time.monotonic() - started < 30  # it met itself again and ran into the limit
        assert result.content.count("ran \u0436 </script>") == 1, result.content
        assert "load; kept=undefined" in result.content
        if sys.platform != "linux":  # Chrome's fault: see test_page_tests.py
            assert "load; kept=yes" in result.content
        assert "starts with empty storage" in result.content


def test_a_picture_that_ends_before_the_page_says_so(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "p.html").write_text(
        "<!doctype html><body style='margin:0'><div style='height:1500px'>x</div></body>",
        encoding="utf-8",
    )
    tool = browser.PageScreenshotTool(found)
    said = {}
    for height in (600, 1480, 1500):
        args = {"target": "p.html", "height": height, "wait_ms": 0}
        result = asyncio.run(tool.run(args, _ctx(tmp_path)))
        assert not result.is_error, result.content
        said[height] = result.content
    assert "1500 px high: the 900 px below" in said[600]
    assert "height=1500 shows more" in said[600]
    assert "px high" not in said[1480] + said[1500]


def test_a_page_wider_than_the_picture_says_so(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    wide = "<!doctype html><body style='margin:0'><div style='{}width:488px;height:900px'>x</div>"
    (tmp_path / "wide.html").write_text(wide.format(""), encoding="utf-8")
    boxed = wide.format("").replace("<div", "<main style='overflow:auto'><div") + "</main>"
    (tmp_path / "boxed.html").write_text(boxed, encoding="utf-8")
    tool = browser.PageScreenshotTool(found)
    said = {}
    for name, more in (
        ("wide", {"width": 375}),
        ("wide", {"width": 500}),
        ("wide", {"width": 375, "region": [0, 0, 100, 100]}),
        ("boxed", {"width": 375}),
    ):
        args = {"target": f"{name}.html", "wait_ms": 0, **more}
        result = asyncio.run(tool.run(args, _ctx(tmp_path)))
        assert not result.is_error, result.content
        said[name, more["width"], "region" in more] = result.content
    for region in (False, True):
        assert "488 px wide in a window of 375 px" in said["wide", 375, region]
    # wide enough, or a box of its own that scrolls: nothing to say
    assert "px wide" not in said["wide", 500, False] + said["boxed", 375, False]


def test_a_part_of_the_page_is_shown_enlarged(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "p.html").write_text(
        "<!doctype html><body style='margin:0;height:1500px'>x</body>", encoding="utf-8"
    )
    tool = browser.PageScreenshotTool(found)
    args = {"target": "p.html", "region": [10, 1300, 200, 100], "wait_ms": 0}
    result = asyncio.run(tool.run(args, _ctx(tmp_path)))
    assert not result.is_error, result.content
    assert "Only the part 200x100 at x=10, y=1300, enlarged 4 times" in result.content
    data = result.meta["image_png"]
    size = (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big"))
    assert size == (800, 400)
    for wrong in ([1, 2, 3], [0, 0, 0, 10], ["a", 0, 1, 1], [-5, 0, 10, 10]):
        result = asyncio.run(tool.run({**args, "region": wrong}, _ctx(tmp_path)))
        assert result.is_error
        assert "`region` is" in result.content


def test_one_browser_takes_the_dark_the_narrow_and_the_whole_page(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "p.html").write_text(
        "<!doctype html><style>body{margin:0;height:1500px;background:#fff}"
        "@media (prefers-color-scheme: dark){body{background:#000}}</style>"
        "<script>console.log(matchMedia('(prefers-color-scheme: dark)').matches)</script>",
        encoding="utf-8",
    )
    tool = browser.PageScreenshotTool(found)
    shots = [
        browser.Shot(800, 600, whole=True),
        browser.Shot(800, 600, dark=True),
        browser.Shot(375, 700, whole=True),
    ]
    pictures, broken = asyncio.run(tool.views(tmp_path / "p.html", shots, 100))
    assert not broken
    sizes = [(int.from_bytes(p[16:20], "big"), int.from_bytes(p[20:24], "big")) for p in pictures]
    assert sizes == [(800, 1500), (800, 600), (375, 1500)]
    (tmp_path / "bad.html").write_text("<p>x</p><script>go(); let go = 1</script>")
    pictures, broken = asyncio.run(tool.views(tmp_path / "bad.html", shots[1:2], 100))
    assert (len(pictures), broken) == (1, True)
    result = asyncio.run(tool.run({"target": "p.html", "dark": True}, _ctx(tmp_path)))
    assert "system set to dark" in result.content
    assert "- true" in result.content
    result = asyncio.run(tool.run({"target": "p.html"}, _ctx(tmp_path)))
    assert "- false" in result.content


def test_the_page_gets_the_whole_picture_and_can_run_past_it(monkeypatch, tmp_path):
    """The page's viewport is the picture's size from the start: a canvas sized once at
    load covers the last row and column, and page time passes for animations."""
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    (tmp_path / "c.html").write_text(
        "<body style='margin:0;overflow:hidden;background:#000'><canvas></canvas><script>"
        "const c = document.querySelector('canvas'), g = c.getContext('2d');"
        "c.width = innerWidth; c.height = innerHeight; c.style.display = 'block';"
        "g.fillStyle = '#0f0'; g.fillRect(0, 0, c.width, c.height);"
        "onresize = () => console.log('resized');"
        "let n = 0, t0 = performance.now(); (function f() { n++; requestAnimationFrame(f); })();"
        "setTimeout(() => console.log('size', innerWidth, innerHeight, 'moved', n > 5), 900);"
        "</script></body>",
        encoding="utf-8",
    )
    tool = browser.PageScreenshotTool(found)
    args = {"target": "c.html", "width": 640, "height": 480, "wait_ms": 1000}
    result = asyncio.run(tool.run(args, _ctx(tmp_path)))
    assert not result.is_error, result.content
    assert "size 640 480 moved true" in result.content
    assert "resized" not in result.content
    png = result.meta["image_png"]
    assert (int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")) == (640, 480)
    channels = {2: 3, 6: 4}[png[25]]
    data, at = b"", 8
    while at < len(png):
        length = int.from_bytes(png[at : at + 4], "big")
        if png[at + 4 : at + 8] == b"IDAT":
            data += png[at + 8 : at + 8 + length]
        at += length + 12
    raw, stride = zlib.decompress(data), 640 * channels
    rows, previous = [], bytes(stride)
    for y in range(480):
        kind, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1 :][:stride])
        for i in range(stride):
            left = line[i - channels] if i >= channels else 0
            up, corner = previous[i], previous[i - channels] if i >= channels else 0
            guess = left + up - corner
            paeth = min((left, up, corner), key=lambda v: abs(guess - v))
            line[i] = (line[i] + (0, left, up, (left + up) // 2, paeth)[kind]) & 255
        previous = bytes(line)
        rows.append(previous)
    assert rows[-1][:3] == rows[0][:3] == rows[-1][-channels:][:3] == b"\x00\xff\x00"


def test_a_page_that_never_stops_loading_ends_at_the_limit(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    monkeypatch.setattr(browser, "TIME_LIMIT_S", 6.0)
    (tmp_path / "busy.html").write_text("<script>while (true) {}</script>", encoding="utf-8")
    temp = _own_temp(monkeypatch, tmp_path)
    tool = browser.PageScreenshotTool(found)
    began = time.monotonic()
    result = asyncio.run(tool.run({"target": "busy.html", "wait_ms": 200}, _ctx(tmp_path)))
    assert result.is_error
    assert "did not finish" in result.content
    assert time.monotonic() - began < 40
    assert _leftovers(temp) == []


def test_a_page_that_cannot_be_opened_says_why(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    tool = browser.PageScreenshotTool(found)
    result = asyncio.run(tool.run({"target": "http://127.0.0.1:9/x"}, _ctx(tmp_path)))
    assert result.is_error
    assert "cannot open the page: net::ERR_" in result.content


def test_a_file_address_is_a_page_too(monkeypatch, tmp_path):
    page = tmp_path / "my page.html"
    page.write_text("<p>x</p>", encoding="utf-8")
    tool = browser.PageScreenshotTool("unused")
    asked: list[str] = []

    async def shots(_browser, url, _shots, _wait):
        asked.append(url)
        return 0, "", [(b"png", (1280, 800))]

    monkeypatch.setattr(browser, "_shots", shots)
    for target in (page.as_uri() + "?a=1#b", "my page.html?a=1#b"):
        result = asyncio.run(tool.run({"target": target}, _ctx(tmp_path)))
        assert not result.is_error, result.content
        assert asked[-1] == page.resolve().as_uri() + "?a=1#b"
        assert tool.looked_at == asked[-1]
    away = asyncio.run(tool.run({"target": "file://server/share/a.html"}, _ctx(tmp_path)))
    assert away.is_error
