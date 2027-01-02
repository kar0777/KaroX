"""The slash commands: which method answers each, and the small ones themselves."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from karox6.chat_commands import (
    APPROVAL_MODES,
    COMMAND_ALIASES,
    COMMANDS,
    LIVE_COMMANDS,
    SESSION_COMMANDS,
    format_help,
)
from karox6.chat_diff import show_diff
from karox6.chat_features import INIT_PROMPT, closest_command

if TYPE_CHECKING:
    from karox6.tui import ChatApp


def _handlers(chat: ChatApp) -> dict[str, Callable[[str], Awaitable[None] | None]]:
    """/name -> what it does with the text after it; the async ones are awaited."""
    return {
        "/help": lambda _: chat.commands._show_help(),
        "/clear": lambda _: chat.sessions.clear_screen(),
        "/diff": lambda _: show_diff(chat),
        "/status": lambda _: chat.reports.status(),
        "/cost": lambda _: chat.reports.cost(),
        "/compact": chat.sessions.compact,
        "/new": lambda _: chat.sessions.start_new(),
        "/undo": lambda _: chat.history.undo(),
        "/redo": lambda _: chat.history.redo(),
        "/fork": lambda _: chat.sessions.fork(),
        "/skills": chat.skills.command,
        "/init": chat.commands._init,
        "/paste": lambda _: chat.images.paste(to_draft=False),
        "/copy": chat.reports.copy,
        "/export": chat.reports.export,
        "/mcp": chat.mcp_command.command,
        "/sessions": lambda _: chat.sessions.show_saved(),
        "/resume": chat.sessions.resume,
        "/approve": chat.commands._set_approval,
        "/key": lambda _: chat.models.key_command(),
        "/model": chat.models.model_command,
        "/models": chat.models.models_command,
        "/provider": chat.models.provider_command,
        "/setup": lambda _: chat.models.setup(),
        "/bridge": chat.bridge.command,
        "/update": lambda arg: chat.updates.command(arg.lower()),
        "/effort": chat.effort.command,
        "/fint": chat.fint.command,
        "/reasoning": lambda arg: chat.commands._set_reasoning(arg.lower()),
    }


class Commands:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat

    def runs_now(self, line: str) -> bool:
        """Whether ``line`` is a command that can be answered while a turn runs."""
        name = line.strip().partition(" ")[0].lower()
        return (
            name in LIVE_COMMANDS
            and self.chat._initialize is None
            and self.chat.adopt_model is None
        )

    async def run(self, line: str) -> str | None:
        chat = self.chat
        name, _, rest = line.partition(" ")
        arg = rest.strip()
        name = name.lower()
        if chat.adopt_model is not None:
            # No model yet: the bridge and the plain commands work, the model commands
            # all mean "set one up".
            if name in ("/setup", "/key", "/model", "/models", "/provider"):
                await chat.models.first_setup()
                return None
            if name == "/bridge":
                await chat.bridge.command(arg)
                return None
        if name in SESSION_COMMANDS:
            await chat._ensure_session()
        if name in ("/quit", "/exit", "/q"):
            return "quit"
        if (handler := _handlers(chat).get(name)) is not None:
            done = handler(arg)
            if done is not None:
                await done
        elif (skill := chat.skills.named(name[1:])) is not None:
            from karox6.skills import expand

            await chat._ensure_session()
            await chat.turn(expand(skill, arg), label=line.strip())
        else:
            self._unknown(name)
        return None

    def _show_help(self) -> None:
        chat = self.chat
        chat.write(format_help(chat.paint, chat.approval_mode) + "\n")

    async def _init(self, arg: str) -> None:
        focus = f"\n\nPay special attention to: {arg}" if arg else ""
        await self.chat.turn(INIT_PROMPT + focus, label="/init" + (f" {arg}" if arg else ""))

    def _set_approval(self, arg: str) -> None:
        chat = self.chat
        if arg in APPROVAL_MODES:
            chat.approval_mode = arg
        chat.write(f"dangerous commands: {chat.approval_mode}\n")

    def _set_reasoning(self, arg: str) -> None:
        chat = self.chat
        if arg in ("on", "show", "true", "1"):
            chat.show_reasoning = True
        elif arg in ("off", "hide", "false", "0"):
            chat.show_reasoning = False
        else:
            chat.show_reasoning = not chat.show_reasoning
        chat.write(f"reasoning {'shown' if chat.show_reasoning else 'hidden'}\n")

    def _unknown(self, name: str) -> None:
        chat = self.chat
        known = [spec.name for spec in COMMANDS] + list(COMMAND_ALIASES)
        known += [f"/{s.name}" for s in chat.skills._all()]
        near = closest_command(name, known)
        meant = f"did you mean {chat.paint('cyan', near)}? " if near else ""
        chat.write(f"unknown command {name}; {meant}/help lists commands\n")

    def no_model_hint(self) -> None:
        chat = self.chat
        chat.write(
            "No model here yet. "
            + chat.paint("accent", "/bridge")
            + " lets ChatGPT or Claude in the browser work in this folder; "
            + chat.paint("accent", "/setup")
            + " adds a model with its API key.\n"
        )
