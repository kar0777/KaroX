"""What the tests of the look share."""

from __future__ import annotations

from karox6.tui_text import ANSI, glyph_set

GLYPH = glyph_set("utf-8")


def plain(text: str) -> str:
    return ANSI.sub("", text)
