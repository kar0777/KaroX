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
        chat = self.chat
        if arg:
            try:
                effort, note = resolve_effort(
                    arg,
                    chat.config.provider_name,
                    chat.config.model,
                    chat.config.model_efforts,
                    self.url(),
                )
            except ValueError as exc:
                chat.write(chat.paint("yellow", str(exc)) + "\n")
                return
            # The session reads the config at its next request.
            chat.config.reasoning_effort = effort
            chat.config.effort_chosen = True
            if note:
                chat.write(note + "\n")
        self._show()

    def url(self) -> str | None:
        return getattr(self.chat.provider, "base_url", None) or getattr(
            self, "effort_base_url", None
        )

    def _show(self) -> None:
        chat = self.chat
        now = chat.config.reasoning_effort or "provider default"
        chat.write(f"reasoning effort: {now}\n")
        allowed = allowed_text(
            chat.config.provider_name, chat.config.model, chat.config.model_efforts, self.url()
        )
        chat.write(chat.paint("dim", f"  {allowed}") + "\n")
