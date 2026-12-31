"""The browser's process: started with KaroX's own profile, dies with KaroX."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from karox6.browser.cdp import BrowserError
from karox6.lifetime import join_karox_job

PORT_FILE = "DevToolsActivePort"  # the browser writes its address here
START_TIMEOUT_S = 20.0
WINDOW = (1280, 800)


def start_browser(
    executable: str, profile: Path, *, headless: bool, urls: list[str]
) -> subprocess.Popen[bytes]:
    profile.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        (profile / PORT_FILE).unlink()
    width, height = WINDOW
    argv = [
        executable,
        f"--user-data-dir={profile}",
        "--remote-debugging-port=0",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--disable-features=Translate,MediaRouter,OptimizationHints",
        f"--window-size={width},{height}",
        *(["--headless=new"] if headless else []),
        *urls,
    ]
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    join_karox_job()  # Windows: the browser dies with KaroX, however KaroX ends
    try:
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
    except OSError as exc:
        raise BrowserError(f"cannot start the browser: {exc}") from exc


async def devtools_endpoint(process: subprocess.Popen[bytes], profile: Path) -> str:
    """The address the started browser listens on."""
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        with contextlib.suppress(OSError, ValueError):
            lines = (profile / PORT_FILE).read_text(encoding="utf-8").split()
            if len(lines) >= 2:
                return f"ws://127.0.0.1:{int(lines[0])}{lines[1]}"
        if process.poll() is not None:
            raise BrowserError("the browser exited at start")
        await asyncio.sleep(0.05)
    raise BrowserError(f"the browser did not open its DevTools port in {START_TIMEOUT_S:.0f}s")


def profile_busy(profile: Path) -> bool:
    """Another browser runs with this profile: its lock is held."""
    if sys.platform == "win32":
        lock = profile / "lockfile"
        if not lock.exists():
            return False
        try:
            lock.unlink()  # a stale lock goes; a live one cannot be removed
        except PermissionError:
            return True
        except OSError:
            return False
        return False
    return (profile / "SingletonLock").is_symlink()
