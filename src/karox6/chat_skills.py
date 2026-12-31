"""``/skills`` and the skills called by name."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from karox6.chat_commands import BUILT_IN_NAMES
from karox6.core.digest import clip

if TYPE_CHECKING:
    from karox6.tui import ChatApp


class SkillList:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat

    def _all(self) -> list[Any]:
        """Skills and slash commands found now (a skill added during the chat counts)."""
        chat = self.chat
        from karox6.skills import discover

        if not chat.config.skills:
            return []
        from karox6.core.prompt import find_git_root

        workspace = chat.config.workspace
        try:
            found = discover(
                workspace, chat.config.home, git_root=find_git_root(workspace), commands=True
            )
        except OSError:
            return []
        return [s for s in found if f"/{s.name}" not in BUILT_IN_NAMES]

    def named(self, name: str) -> Any:
        low = name.lower()
        return next((s for s in self._all() if s.name == low), None)

    def command(self, arg: str) -> None:
        chat = self.chat
        found = self._all()
        needle = arg.lower()
        if needle:
            found = [s for s in found if needle in s.name or needle in s.description.lower()]
        if not found:
            where = ".karox/skills, .claude/skills, ~/.karox6/skills, ~/.claude/skills"
            chat.write(f"no skills found ({where}; `karox plugin install` adds more)\n")
            return
        width = min(max(len(s.name) for s in found) + 2, 34)
        for s in found:
            kind = "command" if s.kind == "command" else s.source
            screen = chat._columns() if chat._columns else 100
            text = clip(s.description, max(screen - width - 16, 30))
            chat.write(
                f"  {chat.paint('cyan', ('/' + s.name).ljust(width))}"
                f"{chat.paint('muted', kind.ljust(12))} {text}\n"
            )
        chat.write(
            chat.paint("muted", "  the model loads one when a task fits; /NAME [ARGS] sends it")
            + "\n"
        )
