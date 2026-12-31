"""Where the user's hooks meet a run: before a prompt, around a tool call, at the end."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from karox6.core import events as ev
from karox6.core.config import SessionConfig as SessionConfig  # noqa: PLC0414
from karox6.core.tool_calls import with_hook_notes
from karox6.core.turn import Turn
from karox6.tools.base import (
    ApprovalRequest,
    Tool,
    ToolArgsError,
    ToolResult,
    parse_arguments,
)

if TYPE_CHECKING:
    from karox6.core.session import Session

MAX_STOP_BLOCKS = 3  # a Stop hook may send the model back this many times per run


class HookGate:
    def __init__(self, session: Session) -> None:
        self.session = session
        self._started = False
        self._start_context: list[str] = []  # SessionStart's, until a prompt is accepted
        self.halt = ""  # a hook said {"continue": false}: why

    async def prompt(self, prompt: str, emit: Callable[[ev.Event], None]) -> tuple[str | None, str]:
        """SessionStart (first message of the chat) and UserPromptSubmit: (why the prompt
        is blocked or None, the prompt with the hooks' context)."""
        if not self._started:
            self._started = True
            if self.session.hooks.has("SessionStart"):
                source = "resume" if self.session.resumed else "startup"
                outcome = await self.session.hooks.run(
                    "SessionStart", {"source": source}, match=source
                )
                self._warn(outcome, emit)
                if outcome.halt:
                    self._started = False  # it is asked again with the next message
                    reason = outcome.reason or "(no reason given)"
                    emit(ev.Notice(kind="hook", text=f"a SessionStart hook blocked it: {reason}"))
                    return f"blocked by a hook: {reason}", prompt
                self._start_context = list(outcome.context)
        context = list(self._start_context)  # kept until a prompt gets through
        if self.session.hooks.has("UserPromptSubmit"):
            outcome = await self.session.hooks.run("UserPromptSubmit", {"prompt": prompt})
            self._warn(outcome, emit)
            if outcome.block or outcome.halt:
                reason = outcome.reason or "(no reason given)"
                emit(ev.Notice(kind="hook", text=f"a UserPromptSubmit hook blocked it: {reason}"))
                return f"blocked by a hook: {reason}", prompt
            context += outcome.context
        self._start_context = []
        if context:
            joined = "\n".join(context)
            prompt = f"{prompt}\n\n<hook-context>\n{joined}\n</hook-context>"
        return None, prompt

    async def before_tool(
        self, tool: Tool, args: dict[str, Any], emit: Callable[[ev.Event], None]
    ) -> tuple[str | None, dict[str, Any], list[str]]:
        """(why the call is refused or None, the arguments to run it with, context notes)."""
        if not (self.session.hooks and self.session.hooks.has("PreToolUse")):
            return None, args, []
        outcome = await self.session.hooks.run("PreToolUse", {"tool_input": args}, tool=tool.name)
        self._warn(outcome, emit)
        if outcome.halt:
            self.halt = outcome.reason or "(no reason given)"
        if outcome.block or outcome.halt:
            why = outcome.reason or "(no reason given)"
            return f"Error: a PreToolUse hook blocked this call: {why}", args, []
        if outcome.updated_input is not None:
            try:
                args = parse_arguments(json.dumps(outcome.updated_input), tool.parameters)
            except (ToolArgsError, TypeError, ValueError) as exc:
                why = f"its updatedInput is not valid ({exc})"
                return f"Error: a PreToolUse hook blocked this call: {why}", args, []
            emit(ev.Notice(kind="hook", text=f"a PreToolUse hook changed the {tool.name} call"))
        if outcome.ask is not None:
            call = json.dumps(args, ensure_ascii=False)
            request = ApprovalRequest(
                tool=tool.name, summary=f"{tool.name} {call}", rule="hook", reason=outcome.ask
            )
            if not await self.session.calls.approver(emit)(request):
                why = f"it needs the user's yes, which was not given ({outcome.ask})"
                return f"Error: a PreToolUse hook held this call: {why}", args, []
        return None, args, list(outcome.context)

    async def after_tool(
        self, name: str, args: dict[str, Any], result: ToolResult, emit: Callable[[ev.Event], None]
    ) -> ToolResult:
        if not (self.session.hooks and self.session.hooks.has("PostToolUse")):
            return result
        response = {"output": result.content[:20_000], "is_error": result.is_error}
        outcome = await self.session.hooks.run(
            "PostToolUse", {"tool_input": args, "tool_response": response}, tool=name
        )
        self._warn(outcome, emit)
        if outcome.halt:
            self.halt = outcome.reason or "(no reason given)"
        notes = list(outcome.context)
        if outcome.block:
            notes.insert(0, "a PostToolUse hook objects: " + (outcome.reason or "(no reason)"))
        if notes:
            result.content = with_hook_notes(result.content, notes)
        return result

    async def sends_back(self, turn: Turn) -> bool:
        """Whether a Stop hook sends the model back to work after its final answer."""
        hooks = self.session.hooks
        if not hooks or not hooks.has("Stop") or self.halt:
            return False
        if turn.stop_blocks >= MAX_STOP_BLOCKS:
            return False
        asked = {
            "stop_hook_active": turn.stop_blocks > 0,
            "last_assistant_message": turn.final_text,
        }
        outcome = await hooks.run("Stop", asked)
        self._warn(outcome, turn.emit)
        if not outcome.block or outcome.halt:
            return False
        turn.stop_blocks += 1
        why = outcome.reason or "(no reason given)"
        self.session.notice(
            "hook", f"A Stop hook says the task is not finished yet: {why}", turn.emit
        )
        turn.final_text = ""
        return True

    def _warn(self, outcome: Any, emit: Callable[[ev.Event], None]) -> None:
        for text in outcome.warnings:
            emit(ev.Notice(kind="hook", text=text))  # for the user; the model is not told
