"""Scripts in the page, and browsers that hang."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from tests.browser_kit import leftovers, make_ctx, own_temp

from karox6.tools import browser, browser_run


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
        monkeypatch.setattr(browser_run, "TIME_LIMIT_S", limit)
        began = time.monotonic()
        code, _ = asyncio.run(browser_run.run_browser(_spawner(tmp_path, wait=True), tmp_path))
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
    code, _ = asyncio.run(browser_run.run_browser(_spawner(tmp_path, wait=False), tmp_path))
    assert code == 0
    pid = _child_pid(tmp_path)
    deadline = time.monotonic() + 5
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(pid)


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
    result = asyncio.run(tool.run({"target": "p.html", "script": script}, make_ctx(tmp_path)))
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
        result = asyncio.run(tool.run(args, make_ctx(tmp_path)))
        assert not result.is_error, result.content
        assert time.monotonic() - started < 30  # it met itself again and ran into the limit
        assert result.content.count("ran \u0436 </script>") == 1, result.content
        assert "load; kept=undefined" in result.content
        if sys.platform != "linux":  # a fault of Chrome there
            assert "load; kept=yes" in result.content
        assert "starts with empty storage" in result.content


def test_a_page_that_never_stops_loading_ends_at_the_limit(monkeypatch, tmp_path):
    monkeypatch.delenv("KAROX_BROWSER", raising=False)
    found = browser.find_browser()
    if found is None:
        pytest.skip("no Chromium-family browser installed")
    monkeypatch.setattr(browser_run, "TIME_LIMIT_S", 6.0)
    (tmp_path / "busy.html").write_text("<script>while (true) {}</script>", encoding="utf-8")
    temp = own_temp(monkeypatch, tmp_path)
    tool = browser.PageScreenshotTool(found)
    began = time.monotonic()
    result = asyncio.run(tool.run({"target": "busy.html", "wait_ms": 200}, make_ctx(tmp_path)))
    assert result.is_error
    assert "did not finish" in result.content
    assert time.monotonic() - began < 40
    assert leftovers(temp) == []
