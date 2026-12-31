"""What the chat says of itself: the status bar, the welcome card, the line at the end."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

from karox6 import __version__
from karox6.effort import default_effort
from karox6.tui_status import StatusSnapshot
from karox6.tui_text import _git_branch, banner_text

if TYPE_CHECKING:
    from karox6.tui import ChatApp


class Status:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self._branch: str | None = None

    def branch(self) -> str:
        if self._branch is None:
            self._branch = _git_branch(Path(self.chat.config.workspace))
        return self._branch

    def snapshot(self) -> StatusSnapshot:
        """Current state for the full-screen status bar (never forces session init)."""
        chat = self.chat
        cfg = chat.config
        ws = Path(cfg.workspace)
        has_session = chat._initialize is None and hasattr(chat, "session")
        if has_session:
            s = chat.session
            used = s.context_tokens() if s.messages else 0
            window = cfg.effective_window(s.window_hint())
            pct = min(round(used / window * 100), 100) if window else 0
            cost = s.cost_usd if cfg.price else None
        else:
            cost = None
            window = cfg.effective_window(None)
            pct = 0
        return StatusSnapshot(
            model=cfg.model or "",  # "": no model yet (shown as "setup")
            workspace_name=ws.name or str(ws),
            branch=self.branch(),
            approval_mode=chat.approval_mode,
            context_window=window,
            context_pct=pct,
            cost_usd=cost,
            turn_s=(time.monotonic() - chat.work.started)
            if chat.work.turn_running
            else chat._last_turn_s,
            update=chat.updates.note,
            effort=cfg.reasoning_effort or "",
            effort_default=default_effort(cfg.model or "", chat.effort.url()),
        )

    def exit_summary(self) -> str:
        """One-line summary printed to the normal screen after leaving full-screen TUI."""
        chat = self.chat
        if chat._initialize is None and hasattr(chat, "session"):
            sid = chat.session.session_id
            count = len(chat.session.messages)
            if count:
                return f"Session {sid} ({count} messages) — resume: karox chat --resume {sid}"
            return f"Session {sid} (empty) — resume previous: karox chat --resume last"
        return "KaroX exited — resume previous: karox chat --resume last"

    def banner(self) -> str:
        """The welcome card: what runs where, and the keys a new user needs first."""
        chat = self.chat
        cfg = chat.config
        return banner_text(
            version=__version__,
            model=cfg.model,
            provider=cfg.provider_name,
            workspace=str(cfg.workspace),
            branch=self.branch(),
            approval_mode=chat.approval_mode,
            paint=chat.paint,
            glyph=chat.glyph,
            max_width=chat._columns() if chat._columns is not None else None,
        )
