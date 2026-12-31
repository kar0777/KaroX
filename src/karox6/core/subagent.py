"""The ``agent`` tool: a part of the task is done by a session of its own."""

from __future__ import annotations

import contextlib
import time
from dataclasses import replace
from typing import TYPE_CHECKING

from karox6.core import events as ev
from karox6.tools.base import ToolContext, ToolResult

if TYPE_CHECKING:
    from karox6.core.session import Session

SUBAGENT_MAX_STEPS = 40
SUBAGENT_MAX_SECONDS = 900.0


class Subagents:
    def __init__(self, session: Session) -> None:
        self.session = session
        self._started = 0

    async def spawn(self, prompt: str, label: str, ctx: ToolContext) -> ToolResult:
        """Run a child session on ``prompt``; return its final report as a tool result."""
        from karox6.core.session import Session
        from karox6.tools.agent import SUBAGENT_APPEND
        from karox6.tools.fs import ReadTool
        from karox6.tools.search import GlobTool, GrepTool
        from karox6.tools.shell import ShellTool

        self._started += 1
        number = self._started
        cfg = self.session.config
        config = replace(
            cfg,
            subagents=False,
            memory=False,
            chat=False,
            progress_guard=False,
            snapshot_on_finish=False,
            stream_deltas=False,
            max_steps=min(cfg.max_steps or SUBAGENT_MAX_STEPS, SUBAGENT_MAX_STEPS),
            max_seconds=self._seconds(),
            max_cost_usd=cfg.max_cost_usd and max(cfg.max_cost_usd - self.session.cost_usd, 1e-9),
            system_append="\n\n".join(p for p in (cfg.system_append, SUBAGENT_APPEND) if p),
        )
        child = Session(
            config,
            self.session.provider,
            shell=self.session.shell,
            tools=[ShellTool(self.session.shell), ReadTool(), GrepTool(), GlobTool()],
            session_id=f"{self.session.session_id}.agent-{number}",
        )
        if self.session.hooks:
            child.hooks = self.session.hooks.for_tools(child.session_id)
        tag = f"agent-{number}"
        final, status, reason, steps = "", "error", "", 0
        try:
            async with contextlib.aclosing(child.run(prompt)) as events:
                async for event in events:
                    if isinstance(event, ev.ToolStarted | ev.ToolFinished):
                        ctx.emit(
                            replace(
                                event, call_id=f"{tag}:{event.call_id}", name=f"{tag}/{event.name}"
                            )
                        )
                    elif isinstance(event, ev.Retry):
                        ctx.emit(event)
                    elif isinstance(event, ev.RunFinished):
                        final, status, reason, steps = (
                            event.final_text,
                            event.status,
                            event.reason,
                            event.steps,
                        )
        finally:  # stopped, it has cost what it has
            self.session.usage.add(child.usage)
            self.session.cost_usd += child.cost_usd
            with contextlib.suppress(Exception):
                self.session.store.append(
                    "usage",
                    step=0,
                    usage=child.usage.to_dict(),
                    cost_usd=child.cost_usd,
                    source=tag,
                )
        if not final:
            final = next(
                (
                    m.content
                    for m in reversed(child.messages)
                    if m.role == "assistant" and m.content
                ),
                "",
            )
        head = "" if status == "completed" else f"[subagent stopped: {reason or status}]\n"
        meta = {"subagent": child.session_id, "label": label, "status": status, "steps": steps}
        return ToolResult(
            head + (final or "(the subagent produced no report)"),
            is_error=not final,
            meta=meta,
        )

    def _seconds(self) -> float:
        """A subagent's time limit: its own cap, and never past the parent's deadline."""
        limit = float(
            min(self.session.config.max_seconds or SUBAGENT_MAX_SECONDS, SUBAGENT_MAX_SECONDS)
        )
        if self.session.deadline is not None:
            limit = min(limit, max(self.session.deadline - time.monotonic(), 1.0))
        return limit
