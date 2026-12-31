"""``/effort``: how long the model thinks."""

from __future__ import annotations

from typing import TYPE_CHECKING

from karox6.effort import allowed_text, resolve_effort

if TYPE_CHECKING:
    from karox6.tui import ChatApp


class EffortChoice:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat

    def command(self, arg: str) -> None:
        if arg:
            try:
                effort, note = resolve_effort(
                    arg,
                    self.chat.config.provider_name,
                    self.chat.config.model,
                    self.chat.config.model_efforts,
                    self.url(),
                )
            except ValueError as exc:
                self.chat.write(self.chat.paint("yellow", str(exc)) + "\n")
                return
            # The session reads the config at its next request.
            self.chat.config.reasoning_effort = effort
            self.chat.config.effort_chosen = True
            if note:
                self.chat.write(note + "\n")
        self._show()

    def url(self) -> str | None:
        return getattr(self.chat.provider, "base_url", None) or getattr(
            self, "effort_base_url", None
        )

    def _show(self) -> None:
        now = self.chat.config.reasoning_effort or "provider default"
        self.chat.write(f"reasoning effort: {now}\n")
        allowed = allowed_text(
            self.chat.config.provider_name,
            self.chat.config.model,
            self.chat.config.model_efforts,
            self.url(),
        )
        self.chat.write(self.chat.paint("dim", f"  {allowed}") + "\n")
