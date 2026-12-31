"""Several actions in one call."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING, Any

from karox6.browser.cdp import BrowserError
from karox6.tools.base import ToolArgsError, ToolContext, ToolResult, failure, parse_arguments
from karox6.tools.browser import MADE_EVENTS_NOTE
from karox6.tools.web_spec import ACTIONS, NOT_STEPS, meant

if TYPE_CHECKING:
    from karox6.tools.web import BrowserTool

MAX_STEPS = 40  # actions in one call
STEPS_LIMIT_S = 100.0  # no new step starts after this
STEP_CHARS = 1200  # of one step's result
STEPS_CHARS = 16_000


class Steps:
    def __init__(self, web: BrowserTool) -> None:
        self.web = web

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """Several actions in one call, each through its own checks; the first that fails
        ends the list, and the result says which steps were not done."""
        web = self.web
        steps = self._parse_steps(args)
        if isinstance(steps, ToolResult):
            return steps
        loop = asyncio.get_running_loop()
        end = loop.time() + STEPS_LIMIT_S
        out: list[str] = []
        meta: dict[str, Any] = {}
        made_events = False
        failed = False
        for number, step in enumerate(steps, 1):
            if loop.time() > end:
                out.append(f"Stopped after {STEPS_LIMIT_S:.0f}s: steps {number}-{len(steps)} left.")
                failed = True
                break
            try:
                result = await web._run(step, ctx)
            except BrowserError as exc:
                result = ToolResult(f"Error: {exc}", is_error=True)
            if outside := await web.files.close_outside(ctx):
                result = failure(f"{outside} is outside the files allowed here; its tab is closed")
            if _append_result(result, number, out, meta):
                made_events = True
            if result.is_error:
                failed = True
                if "blocked_rule" in result.meta:
                    meta["blocked_rule"] = result.meta["blocked_rule"]
                left = len(steps) - number
                out.append(
                    f"Stopped at step {number}"
                    + (f"; {left} step(s) after it not done." if left else ".")
                    + (" The steps before it are done: do not repeat them." if number > 1 else "")
                )
                break
        body = "\n".join(out)
        if len(body) > STEPS_CHARS:
            half = STEPS_CHARS // 2
            body = f"{body[:half]}\n... ({len(body) - STEPS_CHARS} chars cut)\n{body[-half:]}"
        return ToolResult(
            body + (MADE_EVENTS_NOTE if made_events else ""), is_error=failed, meta=meta
        )

    def _parse_steps(self, args: dict[str, Any]) -> list[dict[str, Any]] | ToolResult:
        steps = args.get("steps")
        if isinstance(steps, str):
            with contextlib.suppress(ValueError):
                steps = json.loads(steps)
        if not isinstance(steps, list) or not steps:
            return failure('steps needs steps=[{"action": "click", "ref": "e5"}, ...]')
        if len(steps) > MAX_STEPS:
            return failure(f"at most {MAX_STEPS} steps in one call, got {len(steps)}")
        steps = [meant(step) if isinstance(step, dict) else step for step in steps]
        known = [a for a in ACTIONS if a not in NOT_STEPS]
        for number, step in enumerate(steps, 1):
            if not isinstance(step, dict) or step.get("action") not in known:
                return failure(f"step {number} needs action= one of: {', '.join(known)}")
            try:
                steps[number - 1] = parse_arguments(json.dumps(step), self.web.parameters)
            except ToolArgsError as exc:
                return failure(f"step {number}: {exc}; no step was done")
        return steps


def _append_result(result: ToolResult, number: int, out: list[str], meta: dict[str, Any]) -> bool:
    """Keep the last screenshot and return whether the shared event note is needed."""
    text = result.content
    made_events = MADE_EVENTS_NOTE in text
    if made_events:
        text = text.replace(MADE_EVENTS_NOTE, "")
    if len(text) > STEP_CHARS:
        text = text[:STEP_CHARS] + f"... ({len(text)} chars; snapshot shows the page)"
    out.append(f"{number}. {text}")
    if "image_jpeg" in result.meta:
        if "image_jpeg" in meta:
            out[-1] += " (only the last screenshot of the steps is kept)"
        meta["image_jpeg"] = result.meta["image_jpeg"]
    return made_events
