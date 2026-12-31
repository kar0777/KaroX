"""A picture of the page, or of a part of it."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING, Any

from karox6.browser.tab import Tab

if TYPE_CHECKING:
    from karox6.browser.chrome import Chrome


async def screenshot(
    chrome: Chrome, tab: Tab, *, clip: dict[str, float] | None = None, full: bool = False
) -> bytes:
    params: dict[str, Any] = {"format": "jpeg", "quality": 70}
    if clip:  # in the view; a picture's place counts from the top of the page
        left, top = await chrome.call(tab, "[scrollX, scrollY]")
        params["clip"] = {**clip, "x": clip["x"] + left, "y": clip["y"] + top, "scale": 1}
    elif full:
        size = await chrome.call(
            tab, "[innerWidth, Math.min(document.documentElement.scrollHeight, 6000)]"
        )
        params["captureBeyondViewport"] = True
        params["clip"] = {"x": 0, "y": 0, "width": size[0], "height": size[1], "scale": 1}
    reply = await chrome.send(tab, "Page.captureScreenshot", params, timeout=30.0)
    data = base64.b64decode(reply.get("data", ""))
    if not clip and not full:
        width = await chrome.call(tab, "innerWidth")
        tab.shot_scale = (jpeg_width(data) or width) / max(width or 1, 1)
    return data


def jpeg_width(data: bytes) -> int:
    """The width in a JPEG's SOF header (no image library)."""
    index = 2
    while index + 9 < len(data):
        if data[index] != 0xFF:
            return 0
        marker = data[index + 1]
        size = int.from_bytes(data[index + 2 : index + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2):
            return int.from_bytes(data[index + 7 : index + 9], "big")
        index += 2 + size
    return 0
