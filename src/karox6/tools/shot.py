"""A picture of the screen, and the windows it can be of."""

from __future__ import annotations

from dataclasses import dataclass

from karox6.tools.png import ScreenError

DEFAULT_WIDTH = 1600
MAX_WIDTH = 2560
MIN_WIDTH = 320
# Base64 makes this ~2 MB of reply; hosted clients drop much bigger tool results.
PNG_LIMIT = 1_500_000


@dataclass(slots=True)
class Shot:
    png: bytes
    width: int
    height: int
    what: str  # what was captured, for the reply text


@dataclass(slots=True)
class Window:
    hwnd: int
    title: str
    left: int
    top: int
    width: int
    height: int
    minimized: bool


def fits(png: bytes, width: int) -> bool:
    return len(png) <= PNG_LIMIT or width <= MIN_WIDTH


def _smaller(width: int, size: int) -> int:
    """A width whose PNG should fit PNG_LIMIT (bytes grow with the pixel count)."""
    return max(MIN_WIDTH, int(width * min(0.85, (PNG_LIMIT / size) ** 0.5)))


def _find(windows: list[Window], query: str) -> tuple[Window, int]:
    wanted = query.casefold()
    matches = [w for w in windows if wanted in w.title.casefold()]
    exact = [w for w in matches if w.title.casefold() == wanted]
    if not matches:
        titles = ", ".join(f'"{w.title}"' for w in windows[:15])
        raise ScreenError(
            f"no visible window title contains {query!r}; visible windows: {titles or 'none'}"
        )
    return (exact or matches)[0], len(matches)
