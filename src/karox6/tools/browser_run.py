"""Run a headless browser once for a picture of a page."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from karox6.browser.cdp import CDP, CDPError
from karox6.browser.ws import ConnectionClosed
from karox6.lifetime import Job, join_karox_job
from karox6.tools.proc import kill_tree, see_through

LOAD_LIMIT_S = 40.0  # a page that has not loaded by then is shown as it is
STDERR_KEEP = 256 * 1024  # bytes of the browser's log kept (console lines are in it)
JOB_MEMORY_MB = 2048  # Windows: the browser's whole process tree may not commit more
TIME_LIMIT_S = 90.0


@dataclass(frozen=True)
class Shot:
    """One picture: the viewport, the system's theme and the part of the page."""

    width: int
    height: int
    dark: bool = False
    region: tuple[float, float, float, float] | None = None  # x, y, width, height, enlarged


def scale(region: tuple[float, float, float, float]) -> float:
    return round(max(1.0, min(4.0, 1000 / max(region[2], region[3]))), 1)


async def _page_size(send: Callable[..., Awaitable[dict[str, Any]]]) -> tuple[int, int]:
    with contextlib.suppress(CDPError, ValueError, TypeError):
        size = (await send("Page.getLayoutMetrics")).get("cssContentSize", {})
        return int(size.get("width") or 0), int(size.get("height") or 0)
    return 0, 0


async def capture(
    folder: Path, url: str, shot: Shot, wait: int, taken: list[tuple[bytes, tuple[int, int]]]
) -> None:
    """Open ``url`` in a viewport of exactly the asked size, let it run
    ``wait`` ms after it has loaded and put the picture into ``taken`` with the width and
    height of the whole page (0: not known).

    Chromium's own ``--screenshot`` gives the page a viewport smaller by the window's
    frame (1264x705 for 1280x800) and stretches it right before the shot, too late for a
    canvas to be drawn again: the picture had an empty strip the page did not cause. Its
    ``--virtual-time-budget`` fires timers but gave requestAnimationFrame 2 frames in
    2.5 s, so animations stood still; the wait is real time now."""
    port_file = folder / "profile" / "DevToolsActivePort"
    lines: list[str] = []
    while len(lines) < 2:  # ended by run_browser's time limit, or when the browser exits
        with contextlib.suppress(OSError):
            lines = port_file.read_text(encoding="utf-8").split()
        await asyncio.sleep(0.02)
    cdp = await CDP.connect(f"ws://127.0.0.1:{int(lines[0])}{lines[1]}")
    try:
        loaded = asyncio.Event()

        def on_event(method: str, _params: dict[str, Any], _session: str | None) -> None:
            if method == "Page.loadEventFired":
                loaded.set()

        cdp.listeners.append(on_event)
        targets = (await cdp.send("Target.getTargets"))["targetInfos"]
        page = next((t["targetId"] for t in targets if t["type"] == "page"), None)
        if page is None:
            raise CDPError("the browser opened no page")
        attach = {"targetId": page, "flatten": True}
        tab = (await cdp.send("Target.attachToTarget", attach))["sessionId"]

        async def send(method: str, **params: Any) -> dict[str, Any]:
            return await cdp.send(method, params, session=tab, timeout=TIME_LIMIT_S)

        await send("Page.enable")

        async def run_for(seconds: float) -> None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(loaded.wait(), seconds)

        theme = {"name": "prefers-color-scheme", "value": "dark" if shot.dark else "light"}
        await send("Emulation.setEmulatedMedia", features=[theme])
        await send(
            "Emulation.setDeviceMetricsOverride",
            width=shot.width,
            height=shot.height,
            deviceScaleFactor=1,
            mobile=False,
        )
        loaded.clear()
        opened = await send("Page.navigate", url=url)
        if opened.get("errorText"):
            raise CDPError(f"cannot open the page: {opened['errorText']}")
        await run_for(LOAD_LIMIT_S)  # still loading after that: show what there is
        end = time.monotonic() + LOAD_LIMIT_S
        while loaded.is_set() and time.monotonic() < end:  # a reload: wait anew
            loaded.clear()
            await run_for(wait / 1000)
        size = await _page_size(send)
        options: dict[str, Any] = {"format": "png"}
        if shot.region:
            names = ("x", "y", "width", "height")
            clip = dict(zip(names, shot.region, strict=True))
            options["clip"] = {**clip, "scale": scale(shot.region)}
            options["captureBeyondViewport"] = True
        picture = await send("Page.captureScreenshot", **options)
        taken.append((base64.b64decode(picture["data"]), size))
        with contextlib.suppress(CDPError):
            await cdp.send("Browser.close", timeout=5.0)
    finally:
        await cdp.close()


async def run_browser(
    argv: list[str], cwd: Path, drive: Callable[[], Awaitable[None]] | None = None
) -> tuple[int | None, str]:
    """Run the browser; (exit code or None after the time limit, the tail of its stderr).
    ``drive`` steers it meanwhile; when that ends (or fails) the browser is done.

    Everything it starts dies with it: on Windows a job object that kills the whole tree
    when closed (and caps its memory), elsewhere its own process group."""
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        # below normal even when commands keep the normal priority: it is ours
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.BELOW_NORMAL_PRIORITY_CLASS
        )
    else:
        kwargs["start_new_session"] = True
    join_karox_job()  # Windows: it also dies with KaroX, however KaroX ends
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
    except OSError as exc:
        return 1, f"cannot start the browser: {exc}"
    job = Job.holding(proc.pid, JOB_MEMORY_MB)
    tail = _Tail()
    reader = asyncio.ensure_future(tail.pump(proc.stderr))
    try:
        if drive is not None:
            return await _driven(proc, drive, reader, tail)
        try:
            await asyncio.wait_for(_exited(proc), TIME_LIMIT_S)
        except TimeoutError:
            return None, ""
        # Its output is complete once every process holding the pipe is gone.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(reader), 5.0)
        return proc.returncode, tail.text()
    finally:
        await see_through(_stop(proc, job, reader))


async def _driven(
    proc: asyncio.subprocess.Process,
    drive: Callable[[], Awaitable[None]],
    reader: asyncio.Future[Any],
    tail: _Tail,
) -> tuple[int | None, str]:
    work = asyncio.ensure_future(drive())
    ended = asyncio.ensure_future(_exited(proc))
    try:
        done, _ = await asyncio.wait(
            {work, ended}, timeout=TIME_LIMIT_S, return_when=asyncio.FIRST_COMPLETED
        )
        if not done:
            return None, ""
        problem = ""
        if work in done:
            try:
                work.result()
            except (CDPError, ConnectionClosed, OSError, ValueError, LookupError) as exc:
                problem = f"\n{type(exc).__name__}: {exc}"
        with contextlib.suppress(TimeoutError):  # its log is complete when it is gone
            await asyncio.wait_for(asyncio.shield(reader), 5.0)
        return proc.returncode or 0, tail.text() + problem
    finally:
        for task in (work, ended):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def _stop(
    proc: asyncio.subprocess.Process, job: Job | None, reader: asyncio.Future[Any]
) -> None:
    if job is not None:
        job.close()  # kills every process of the tree, the ones that outlived the leader too
    elif sys.platform != "win32":
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, 9)  # the group outlives its leader; SIGKILL
    if proc.returncode is None:
        await asyncio.to_thread(kill_tree, proc.pid)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(_exited(proc), 5.0)
    # With the tree gone the pipe reaches its end: let the reader and the transport
    # finish, then close what is still open (an unclosed pipe transport is a leak).
    with contextlib.suppress(Exception):
        await asyncio.wait_for(asyncio.shield(reader), 3.0)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), 3.0)
    if not reader.done():
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await reader
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        with contextlib.suppress(Exception):
            transport.close()


class _Tail:
    """The last STDERR_KEEP bytes of a stream: a page that logs without end costs no
    more memory than that."""

    def __init__(self) -> None:
        self.data = bytearray()

    async def pump(self, stream: asyncio.StreamReader | None) -> None:
        if stream is None:
            return
        while chunk := await stream.read(65536):
            self.data += chunk
            if len(self.data) > 2 * STDERR_KEEP:
                del self.data[:-STDERR_KEEP]

    def text(self) -> str:
        return bytes(self.data[-STDERR_KEEP:]).decode("utf-8", "replace")


def remove(folder: Path) -> None:
    """Delete the throwaway profile; a browser process still closing may hold a file for
    a moment on Windows, for several seconds on a busy machine."""
    for attempt in range(10):
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return
        time.sleep(0.2 * (attempt + 1))


async def _exited(proc: asyncio.subprocess.Process) -> int:
    """Wait for the process itself to end. ``proc.wait()`` also waits for its pipes to
    close, which a child that outlives the browser keeps open until it is killed."""
    while proc.returncode is None:
        await asyncio.sleep(0.1)
    return proc.returncode
