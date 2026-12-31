"""``page_screenshot``: open a page in the installed Chrome / Edge / Chromium (headless, on the
real GPU) and return the picture plus the page's console messages.

No Playwright, no server: one browser process per call with a throwaway profile, at
most one at a time, below-normal priority on Windows, a hard time limit that kills the
whole process tree, and the profile folder removed afterwards. Agents building web pages,
canvas or WebGL scenes used to assemble their own headless browsers with software
rendering (about a second per frame, colours that differ from a real GPU) and spent
hundreds of steps on pixel statistics instead of looking.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.request import url2pathname

from karox6.tools.base import ToolContext, ToolResult
from karox6.tools.browser_run import TIME_LIMIT_S, Shot, capture, remove, run_browser, scale

DEFAULT_WAIT_MS = 2500
MAX_WAIT_MS = 20_000
MAX_SIDE = 2560
CUT_PX = 40  # a page this much higher than the picture is worth a word
MAX_CONSOLE_LINES = 30
MAX_SCRIPT_CHARS = 20_000
COPY_PREFIX = ".karox-shot-"
RAN = "karox-shot-script-ran"  # name of a tab whose script has run
# new Chromium: `:CONSOLE:5] "text", source: url (5)`; older: `:CONSOLE(5)] ...`
# A message may span lines (an error's stack) and contain `", source:` itself: it ends at
# the `", source: url (line)` that closes a log line.
_CONSOLE = re.compile(
    r':CONSOLE(?::\d+|\(\d+\))?\]\s*"(?P<text>.*?)",\s*source:\s*'
    r"(?P<source>[^\r\n]*?\(\d+\))[ \t]*\r?$",
    re.DOTALL | re.MULTILINE,
)

# Events a script makes itself; plain input/change events are how a script sets a field.
MADE_EVENTS = re.compile(
    r"new\s+(?:window\.)?(?:Drag|Pointer|Mouse|Keyboard|Touch|Focus|Clipboard)Event\b"
)
MADE_EVENTS_NOTE = (
    "\n[events a script makes are not real input: the browser moves no focus, fires no blur, "
    "click or dragend of its own and types nothing, so a passing check can hide a broken page. "
    "Check clicks, keys and dragging with browser click, type, press and drag (steps runs a "
    "list of them in one call)]"
)
STORES = re.compile(r"\b(?:localStorage|sessionStorage|indexedDB)\b")
STORES_NOTE = (
    "\nEvery screenshot starts with empty storage: what this script stored is gone now. To take "
    "several steps on one page use browser."
)

_WINDOWS_PATHS = (
    r"Google\Chrome\Application\chrome.exe",
    r"Microsoft\Edge\Application\msedge.exe",
    r"Chromium\Application\chrome.exe",
    r"BraveSoftware\Brave-Browser\Application\brave.exe",
)
_MAC_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
_UNIX_NAMES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "microsoft-edge-stable",
)


def find_browser() -> str | None:
    """A Chromium-family browser: KAROX_BROWSER, then the usual install places. Only
    looks at files (no process is started)."""
    wanted = os.environ.get("KAROX_BROWSER", "").strip()
    if wanted:
        if wanted in ("0", "off", "none"):
            return None
        return wanted if Path(wanted).is_file() else shutil.which(wanted)
    if sys.platform == "win32":
        roots = [
            os.environ.get(name, "")
            for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
        ]
        for root in filter(None, roots):
            for tail in _WINDOWS_PATHS:
                candidate = Path(root) / tail
                if candidate.is_file():
                    return str(candidate)
        return None
    if sys.platform == "darwin":
        for path in _MAC_PATHS:
            if Path(path).is_file():
                return path
    for name in _UNIX_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return None


def console_lines(log: str) -> list[str]:
    """The page's console messages (and uncaught errors) from Chromium's stderr log."""
    found: list[str] = []
    for match in _CONSOLE.finditer(log):
        source = match["source"].strip()
        where = re.sub(r"^.*/", "", source)  # "file:///C:/x/page.html (12)" -> "page.html (12)"
        lines = [ln.strip() for ln in match["text"].splitlines() if ln.strip()]
        found.append(f"{' | '.join(lines)[:600]}  [{where[:80]}]")
    return found


class PageScreenshotTool:
    name = "page_screenshot"
    description = (
        "Open a web page (an .html file in the workspace or an http(s) URL, e.g. your dev "
        "server) in a real headless browser on the machine's GPU and look at it: returns a "
        "PNG screenshot and the page's console messages and uncaught errors. Use it to check "
        "what you build for the browser (layout, canvas, WebGL/Three.js scenes, animations) "
        "instead of guessing from code or pixel numbers; take several with different "
        "`wait_ms` to see motion. The page runs for `wait_ms` after it has loaded "
        "(timers and requestAnimationFrame run in real time). One call takes a few seconds. "
        "`script` runs your JavaScript in the page after its own scripts (move the camera, "
        "hide objects, console.log values: the output comes back); the page must expose what "
        "you touch, e.g. window.debug = { camera, scene }. To check clicks, typing, keys and "
        "dragging use the browser tool: it sends real input, while events a script makes skip "
        "what the browser itself does. Prefer the two to writing Playwright or Puppeteer "
        "scripts. A file target may carry ?query or #hash. If you "
        "still need Playwright, launch it with channel 'chrome' (GPU): its bundled headless "
        "shell renders WebGL on the CPU, slowly, with different colours, loading the machine."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "target": {
                "type": "string",
                "description": "Path of an .html file (relative to the workspace) or an "
                "http(s):// URL.",
            },
            "width": {"type": "integer", "description": "Viewport width in px (default 1280)."},
            "height": {"type": "integer", "description": "Viewport height in px (default 800)."},
            "dark": {
                "type": "boolean",
                "description": "Show the page as with the system set to dark "
                "(prefers-color-scheme).",
            },
            "region": {
                "type": "array",
                "items": {"type": "number"},
                "description": "[x, y, width, height] in CSS px from the top left of the page: "
                "only this part, enlarged up to 4 times. For small text, icons, corners.",
            },
            "wait_ms": {
                "type": "integer",
                "description": f"Time between the load and the shot (default {DEFAULT_WAIT_MS}, "
                f"max {MAX_WAIT_MS}).",
            },
            "script": {
                "type": "string",
                "description": "JavaScript run as a module after the page's own scripts "
                "(import and await allowed), before `wait_ms` elapses; errors and console "
                "output are reported. Workspace files only; it runs on a copy of the page "
                "next to it (.karox-shot-*.html), so location differs.",
            },
        },
        "required": ["target"],
    }
    read_only = False  # starts a browser; never two at once

    def __init__(self, browser: str) -> None:
        self.browser = browser
        self.looked_at = ""  # the address of the last page shown
        self._lock: asyncio.Lock | None = None

    def _lock_(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        target = _page_target(args, ctx)
        if isinstance(target, ToolResult):
            return target
        url, shown, path, suffix = target
        self.looked_at = url
        width = _clamp(args.get("width"), 1280, 200, MAX_SIDE)
        height = _clamp(args.get("height"), 800, 200, MAX_SIDE)
        wait_ms = _clamp(args.get("wait_ms"), DEFAULT_WAIT_MS, 0, MAX_WAIT_MS)
        dark = args.get("dark") is True
        region = _region(args.get("region"))
        if args.get("region") and region is None:
            return ToolResult("Error: `region` is [x, y, width, height] in px.", is_error=True)
        script = str(args.get("script") or "")
        copy: Path | None = None
        if script.strip():
            if path is None:
                return ToolResult(
                    "Error: `script` works on workspace files; for a URL, expose a debug "
                    "view through its query string or use Playwright with channel 'chrome'.",
                    is_error=True,
                )
            if len(script) > MAX_SCRIPT_CHARS:
                return ToolResult(
                    f"Error: `script` is longer than {MAX_SCRIPT_CHARS} characters.", is_error=True
                )
            # A copy next to the page (relative imports and assets still resolve) with the
            # script appended; removed after the shot.
            page = path.resolve()
            _remove_stale_copies(page.parent)
            copy = page.with_name(f"{COPY_PREFIX}{os.urandom(4).hex()}.html")
            try:
                copy.write_bytes(_with_script(page.read_bytes(), script))
            except OSError as exc:
                with contextlib.suppress(OSError):
                    copy.unlink()
                return ToolResult(f"Error: cannot prepare the page: {exc}", is_error=True)
            url = copy.as_uri() + suffix
        try:
            result = await self._shoot(
                url, shown, Shot(width, height, dark, region=region), wait_ms
            )
            if MADE_EVENTS.search(script):
                result.content += MADE_EVENTS_NOTE
            if STORES.search(script):
                result.content += STORES_NOTE
            if copy is not None and path is not None:  # console sources name the page
                result.content = result.content.replace(copy.name, path.name)
            return result
        finally:
            if copy is not None:
                with contextlib.suppress(OSError):
                    copy.unlink()

    async def _shoot(self, url: str, shown: str, shot: Shot, wait: int) -> ToolResult:
        width, height = shot.width, shot.height
        async with self._lock_():  # one browser at a time: a few hundred MB each
            code, log, taken = await _shot(self.browser, url, shot, wait)
        if code is None:
            return ToolResult(
                f"Error: the browser did not finish within {TIME_LIMIT_S:.0f}s (stopped). "
                "A script that never returns, or a scene too heavy for this machine, "
                "keeps it from being captured.",
                is_error=True,
            )
        messages = console_lines(log)
        if not taken:
            tail = " ".join(log.strip().splitlines()[-3:])[:400]
            return ToolResult(f"Error: no screenshot (browser exit {code}). {tail}", is_error=True)
        data, (page_width, page_height) = taken[0]
        theme = ", system set to dark" if shot.dark else ""
        lines = [f"Screenshot of {shown} ({width}x{height}{theme}, {wait} ms after it loaded)."]
        if shot.region:
            x, y, w, h = shot.region
            lines.append(
                f"Only the part {w:g}x{h:g} at x={x:g}, y={y:g}, enlarged "
                f"{scale(shot.region):g} times (the page is {page_height} px high)."
            )
        elif page_height > height + CUT_PX:  # else the model takes the first screen for the page
            most = min(page_height, MAX_SIDE)
            more = f" (height={most} shows more)" if most > height else ""
            lines.append(
                f"The page is {page_height} px high: the {page_height - height} px below the "
                f"picture are not in it. Look at them too{more}."
            )
        if page_width > width + 1:  # the picture ends at the window and shows nothing of it
            lines.append(
                f"The page is {page_width} px wide in a window of {width} px: it scrolls "
                f"sideways, and the {page_width - width} px on the right are out of sight."
            )
        if messages:
            lines.append(f"Console ({len(messages)} message(s)):")
            lines += [f"- {m}" for m in messages[:MAX_CONSOLE_LINES]]
            if len(messages) > MAX_CONSOLE_LINES:
                lines.append(f"- ... {len(messages) - MAX_CONSOLE_LINES} more")
        else:
            lines.append("Console: no messages, no uncaught errors.")
        lines.append("The picture follows this result.")
        return ToolResult(
            "\n".join(lines), meta={"image_png": data, "console_messages": len(messages)}
        )


def _page_target(
    args: dict[str, Any], ctx: ToolContext
) -> tuple[str, str, Path | None, str] | ToolResult:
    raw = str(args.get("target") or "").strip()
    if not raw:
        return ToolResult("Error: `target` is empty.", is_error=True)
    if raw.lower().startswith("file:"):  # the address the browser tool gives
        parts = urlsplit(raw)
        if parts.netloc in ("", "localhost"):
            raw = url2pathname(parts.path) + re.sub(r"^[^?#]*", "", raw)
    if re.match(r"^https?://", raw, re.IGNORECASE):
        return raw, raw, None, ""
    suffix = ""
    path = ctx.resolve(raw)
    if not path.is_file():
        match = re.match(r"^(?P<file>[^?#]+)(?P<rest>[?#].*)$", raw)
        path = ctx.resolve(match["file"]) if match else path
        suffix = match["rest"] if match else ""
    if not path.is_file():
        return ToolResult(f"Error: {raw} is not a file.", is_error=True)
    return path.resolve().as_uri() + suffix, raw, path, suffix


def _with_script(html: bytes, script: str) -> bytes:
    """The page's bytes as they are, then ``script`` as its last module script: after
    the end of the document a parser still puts it in the body, and nothing of the page
    is searched, decoded or re-encoded. Top level, so `import` and `await` work; an
    error shows in the console as an uncaught one.

    It runs in the first document of the tab only: a script that reloads the page would
    otherwise meet itself again and reload without end. The tab's name outlives a reload
    and a cleared storage."""
    body = json.dumps("<script type=module>\n" + script.replace("</script", "<\\/script"))
    once = (
        f"if(window.name!=={RAN!r}){{window.name={RAN!r};"
        f"document.write({body.replace('<', chr(92) + 'u003c')}+'\\n\\u003c/script>')}}"
    )
    return html + b"\n<script>" + once.encode("utf-8") + b"</script>\n"


def _remove_stale_copies(folder: Path) -> None:
    """Copies left by a KaroX that was killed during a shot."""
    cutoff = time.time() - 600
    with contextlib.suppress(OSError):
        for stale in folder.glob(f"{COPY_PREFIX}*.html"):
            if not re.fullmatch(re.escape(COPY_PREFIX) + r"[0-9a-f]{8}\.html", stale.name):
                continue  # not one of ours
            with contextlib.suppress(OSError):
                if stale.stat().st_mtime < cutoff:
                    stale.unlink()


def _clamp(value: Any, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return default
    return max(low, min(high, int(value)))


async def _shot(
    browser: str, url: str, shot: Shot, wait: int
) -> tuple[int | None, str, list[tuple[bytes, tuple[int, int]]]]:
    """Run the browser: its exit code (None: the time limit), its log and the picture
    with the width and height of the whole page (nothing when none was taken)."""
    taken: list[tuple[bytes, tuple[int, int]]] = []
    folder = Path(tempfile.mkdtemp(prefix="karox-shot-"))
    try:
        argv = [
            browser,
            "--headless=new",
            f"--user-data-dir={folder / 'profile'}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-sync",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-default-apps",
            "--mute-audio",
            "--hide-scrollbars",
            "--js-flags=--max-old-space-size=1024",  # a runaway page cannot eat the RAM
            "--enable-logging=stderr",
            "--v=0",
            f"--window-size={shot.width},{shot.height}",
            "--remote-debugging-port=0",
        ]
        if url.startswith("file:"):
            argv.append("--allow-file-access-from-files")  # its own local ES modules
        argv.append("about:blank")
        code, log = await run_browser(argv, folder, lambda: capture(folder, url, shot, wait, taken))
    finally:
        await asyncio.to_thread(remove, folder)
    return code, log, taken


def _region(value: Any) -> tuple[float, float, float, float] | None:
    """The part of the page asked for, or None when it is not four usable numbers."""
    if not isinstance(value, list) or len(value) != 4:
        return None
    if not all(isinstance(v, int | float) and not isinstance(v, bool) for v in value):
        return None
    x, y, width, height = (float(v) for v in value)
    if min(x, y) < 0 or min(width, height) < 1 or max(width, height) > MAX_SIDE:
        return None
    return x, y, width, height
