"""Screenshots for a model: the whole desktop or one window, as a PNG.

Capture only: nothing here moves, focuses, restores or sends input to any window.
Windows uses GDI through ctypes (no dependencies); macOS and Linux call the system's
screenshot tool.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

from karox6.tools.base import ToolContext, ToolResult
from karox6.tools.png import ScreenError
from karox6.tools.screen_posix import _posix_capture
from karox6.tools.screen_windows import _win_capture, _win_windows
from karox6.tools.shot import DEFAULT_WIDTH, MAX_WIDTH, MIN_WIDTH, Shot

CAPTURE_TIMEOUT_S = 30


class ScreenshotTool:
    name = "screenshot"
    description = (
        "See the user's screen: a PNG of the whole desktop (all monitors), or of one window "
        "given by 'window' (part of its title), captured even when other windows cover it "
        "and without bringing it to the front. list_windows: true lists the visible windows "
        "instead. Capture only: nothing is clicked, typed or moved."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "window": {
                "type": "string",
                "description": "part of a window title, case-insensitive (default: the whole "
                "desktop)",
            },
            "max_width": {
                "type": "integer",
                "description": f"shrink the image to at most this many pixels wide (default "
                f"{DEFAULT_WIDTH}, max {MAX_WIDTH})",
            },
            "list_windows": {
                "type": "boolean",
                "description": "true: list visible window titles and sizes as text, no image",
            },
        },
    }
    read_only = True

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            if args.get("list_windows"):
                return ToolResult(await asyncio.to_thread(windows_text))
            width = max(MIN_WIDTH, min(int(args.get("max_width") or DEFAULT_WIDTH), MAX_WIDTH))
            window = str(args.get("window") or "").strip() or None
            shot = await asyncio.wait_for(
                asyncio.to_thread(capture, window, width), CAPTURE_TIMEOUT_S
            )
        except ScreenError as exc:
            return ToolResult(f"Error: {exc}", is_error=True)
        except TimeoutError:
            return ToolResult(f"Error: no capture after {CAPTURE_TIMEOUT_S} s.", is_error=True)
        text = (
            f"Captured {shot.what}; the image is {shot.width}x{shot.height} px "
            f"({len(shot.png) // 1024} KB PNG)."
        )
        return ToolResult(text, meta={"image_png": shot.png})


def capture(window: str | None = None, max_width: int = DEFAULT_WIDTH) -> Shot:
    """The whole desktop, or the topmost visible window whose title contains ``window``."""
    if sys.platform == "win32":
        return _win_capture(window, max_width)
    return _posix_capture(window, max_width)


def windows_text() -> str:
    if sys.platform != "win32":
        raise ScreenError(f"list_windows is not supported on this platform ({sys.platform})")
    windows = _win_windows()
    if not windows:
        return "No visible windows with a title."
    lines = [
        f'"{w.title}" {w.width}x{w.height}' + (" (minimized)" if w.minimized else "")
        for w in windows
    ]
    return "Visible windows, topmost first (title, size in pixels):\n" + "\n".join(lines)


# --- PNG ---------------------------------------------------------------------------------


# --- Windows -----------------------------------------------------------------------------


# --- macOS and Linux ---------------------------------------------------------------------
