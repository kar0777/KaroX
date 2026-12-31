"""Status bars and first frames of the tests."""

from __future__ import annotations

from karox6.tui_status import StatusSnapshot, status_bar_fragments
from karox6.tui_text import glyph_set

GLYPH = glyph_set("utf-8")


def snapshot(**changes):
    values = {
        "model": "deepseek-v4.1-flash",
        "workspace_name": "project",
        "branch": "main",
        "approval_mode": "ask",
        "context_window": 400_000,
        "context_pct": 1,
    }
    values.update(changes)
    return StatusSnapshot(**values)


def bar(width, **changes):
    return "".join(t for _, t in status_bar_fragments(snapshot(**changes), GLYPH, width))
