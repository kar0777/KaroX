"""What is known of one tab and its frames."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

WORLD = "karox"  # the isolated world KaroX's page helpers run in


@dataclass
class Tab:
    target_id: str
    session: str
    inflight: dict[str, float] = field(default_factory=dict)
    console: deque[str] = field(default_factory=lambda: deque(maxlen=40))
    console_total: int = 0  # messages so far, also those no longer kept
    dialog: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)  # said once with the next result
    lines: list[str] | None = None  # the last snapshot, for diffs
    url: str = ""
    navigated: bool = False  # a new document since the last snapshot
    shot_scale: float = 1.0  # screenshot pixels per CSS pixel
    header: str = ""  # the page line last shown (said again only when it changes)
    frames: dict[str, Frame] = field(default_factory=dict)  # by session
    frame_count: int = 0
    loading: set[str] = field(default_factory=set)  # frame ids between start and stop
    frames_changed: float = 0.0  # when a frame last came or went
    dragged: dict[str, Any] | None = None  # what a native drag in progress carries


@dataclass
class Frame:
    """Another site's frame in the page: its own process and CDP session. Its refs carry
    its prefix (f1e3); ``parent_ref`` is its <iframe> in ``parent_session``."""

    session: str
    target_id: str
    prefix: str
    parent_session: str
    parent_ref: str = ""


@dataclass
class PageInfo:
    target_id: str
    url: str = ""
    title: str = ""
