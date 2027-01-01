"""The tool calls of one reply: run (read-only ones side by side), checked, answered."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from karox6.context.spill import limit_output
from karox6.core import events as ev
from karox6.core.messages import Message, ToolCall
from karox6.core.rules import nested_instructions, touched
from karox6.tools.base import (
    Approver,
    Tool,
    ToolArgsError,
    ToolContext,
    ToolResult,
    parse_arguments,
)

if TYPE_CHECKING:
    from karox6.core.session import Session

GENERIC_TOOL_CAP = 60_000


def with_hook_notes(content: str, notes: list[str]) -> str:
    return f"{content}\n[hook] " + "\n[hook] ".join(notes)


class ToolCalls:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.approvals = 0  # questions to the user in this run
        self._ran: dict[int, str] = {}  # id(call) -> result of a tool whose hook was stopped
        self.shelved: set[str] = set()  # tools the model sees by name only (mcp.shelf)

    async def run(
        self, calls: list[ToolCall], ctx: ToolContext, emit: Callable[[ev.Event], None]
    ) -> str | None:
        """Execute one assistant message's calls; append results. Returns a stop reason or None."""
        session = self.session
        asked = calls
        if self.shelved:
            from karox6.mcp.shelf import unwrap

            calls = [self._known(unwrap(call), call) for call in asked]
        results: list[Message | None] = [None] * len(calls)
        index = 0
        sem = asyncio.Semaphore(max(session.config.max_parallel, 1))

        async def one(i: int) -> None:
            async with sem:
                result = await self._run_one(calls[i], ctx, emit)
                # The history pairs a result with the call the model made (mcp_call).
                results[i] = result if asked[i] is calls[i] else replace(result, name=asked[i].name)

        async def read_batch(index: int) -> int:
            end = index + 1
            while end < len(calls):
                nxt = self.lookup(calls[end].name)
                if nxt is None or not nxt.read_only:
                    break
                end += 1
            tasks = [asyncio.create_task(one(i)) for i in range(index, end)]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                # When one tool aborts an approval, gather does not cancel its
                # siblings itself. Wait for all tool cleanup before returning.
                for task in tasks:
                    if not task.done() and not task.cancelling():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            return end

        def save_partial_results() -> None:
            # Cancelled (or a bug) mid-batch: keep the results of the calls that finished,
            # so the history - and a resumed session - shows what was already done.
            for call, own, result in zip(asked, calls, results, strict=True):
                ran = self._ran.pop(id(own), None)
                if result is not None:
                    session.append(result)
                elif ran is not None:
                    session.append(Message("tool", ran, tool_call_id=call.id, name=call.name))

        try:
            while index < len(calls):
                tool = self.lookup(calls[index].name)
                if tool is not None and tool.read_only:
                    index = await read_batch(index)
                else:
                    await one(index)
                    index += 1
        except BaseException:
            save_partial_results()
            raise

        stop: str | None = None
        if session.guard.observe_step([(call.name, call.arguments) for call in calls]):
            what = " + ".join(dict.fromkeys(call.name for call in calls))
            times = session.config.loop_hard_stop
            stop = f"the same {what} call was repeated {times} times in a row"
        notes = session.jobs.drain_notices()
        last = results[-1]
        if notes and last is not None:
            results[-1] = replace(last, content=last.content + "\n\n" + "\n".join(notes))
        try:
            await self._add_rules(calls, results, ctx, emit)
        finally:  # stopped here, the calls have run all the same
            for result in results:
                assert result is not None
                session.append(result)
        for text in session.guard.take_reminders():
            session.notice("loop_guard", text, emit)
        return stop

    async def _add_rules(
        self,
        calls: list[ToolCall],
        results: list[Message | None],
        ctx: ToolContext,
        emit: Callable[[ev.Event], None],
    ) -> None:
        """Show the instruction files of a folder with the first result about it. What was
        shown is read off the conversation, so after a compaction they come again."""
        session = self.session
        shown = {path for m in session.messages for path in m.meta.get("rules", ())}
        paths: list[Path] = []
        for call in calls:
            try:
                args = json.loads(call.arguments or "{}")
                named = touched(call.name, args) if isinstance(args, dict) else []
                found = [ctx.resolve(p) for p in named]
            except (ValueError, OSError, RuntimeError):
                continue
            paths += found
            if call.name == "read":
                shown.update(str(p) for p in found)
        if not paths:
            return
        text, files = await asyncio.to_thread(
            nested_instructions, paths, session.workspace, session.git_root, shown
        )
        last = results[-1]
        if text and last is not None:
            results[-1] = replace(
                last, content=f"{last.content}\n\n{text}", meta={**last.meta, "rules": files}
            )
            root = session.git_root or session.workspace
            names = ", ".join(
                Path(f).relative_to(root).as_posix() if Path(f).is_relative_to(root) else f
                for f in files
            )
            emit(ev.Notice(kind="rules", text=f"instructions read: {names}"))

    def lookup(self, name: str) -> Tool | None:
        tool = self.session.tool_map.get(name)
        if tool is not None:
            return tool
        norm = name.strip().lower().removeprefix("functions.")
        for key, value in self.session.tool_map.items():
            if key.lower() == norm:
                return value
        return None

    def _known(self, inner: ToolCall, asked: ToolCall) -> ToolCall:
        return inner if self.lookup(inner.name) is not None else asked

    async def _run_one(
        self, call: ToolCall, ctx: ToolContext, emit: Callable[[ev.Event], None]
    ) -> Message:
        session = self.session
        emit(ev.ToolStarted(call_id=call.id, name=call.name, arguments=call.arguments))
        started = time.monotonic()
        tool = self.lookup(call.name)
        meta: dict[str, Any] = {}
        pictures: list[Path] = []
        if tool is None:
            names = ", ".join(session.tool_map)
            content, is_error = (
                f"Error: unknown tool {call.name!r}. Available tools: {names}.",
                True,
            )
        else:
            try:
                args = parse_arguments(call.arguments, tool.parameters)
            except ToolArgsError as exc:
                content, is_error = (
                    f"Error: {exc}. Send the call again with corrected arguments.",
                    True,
                )
                if tool.name in self.shelved:
                    schema = json.dumps(tool.parameters, ensure_ascii=False)
                    content += f" {tool.name} takes: {schema}"
                elif tool.name in session.requests.brief:
                    from karox6.mcp.shelf import definition

                    if call.arguments.strip(" {}\n"):
                        content += f"\n\n{definition(tool)}"
                    else:  # called with nothing: the question what it can do
                        content, is_error = definition(tool), False
            else:
                notes: list[str] = []
                if session.gate.halt:  # by an earlier call of this step
                    denied: str | None = (
                        f"Error: not run: a hook ended the run: {session.gate.halt}"
                    )
                else:
                    denied, args, notes = await session.gate.before_tool(tool, args, emit)
                try:
                    if denied is not None:
                        result = ToolResult(denied, is_error=True, meta={"hook": "blocked"})
                    else:
                        if session.snapshotting is not None and not tool.read_only:
                            session.original = ctx.original = await session.snapshotting.result()
                            session.snapshotting = None
                        if not tool.read_only:
                            await session.review.before_change()
                        if session.before_change is not None and not tool.read_only:
                            await session.before_change()
                            session.before_change = None
                        ctx.result_chars = session.result_chars(GENERIC_TOOL_CAP)
                        result = await tool.run(args, ctx)
                        try:
                            result = await session.gate.after_tool(tool.name, args, result, emit)
                        except asyncio.CancelledError:  # stopped in the hook: the tool has run
                            self._ran[id(call)] = result.content[:GENERIC_TOOL_CAP]
                            raise
                    if notes:
                        result.content = with_hook_notes(result.content, notes)
                    content, is_error, meta = result.content, result.is_error, result.meta
                    pictures = list(result.images)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    content, is_error = (
                        f"Error: {tool.name} failed: {type(exc).__name__}: {exc}",
                        True,
                    )
                if tool.name != "read":
                    content, spill = limit_output(
                        content,
                        spill_dir=ctx.session_dir / "spill",
                        name=tool.name,
                        max_chars=session.result_chars(GENERIC_TOOL_CAP),
                    )
                    if spill is not None:
                        meta = {**meta, "spill_path": str(spill)}
        emit(
            ev.ToolFinished(
                call_id=call.id,
                name=call.name,
                is_error=is_error,
                output=content,
                duration_ms=int((time.monotonic() - started) * 1000),
                meta=meta,
            )
        )
        return Message(
            "tool",
            content,
            tool_call_id=call.id,
            name=tool.name if tool is not None else call.name,
            is_error=is_error,
            images=session.pictures.keep(pictures, meta),
        )

    def approver(self, emit: Callable[[ev.Event], None]) -> Approver:
        async def approve(request: Any) -> bool:
            self.approvals += 1  # one count per run: the MCP bridge counts along
            request_id = f"approval-{self.approvals}"
            emit(
                ev.ApprovalRequested(
                    request_id=request_id,
                    tool=request.tool,
                    summary=request.summary,
                    rule=request.rule,
                    reason=request.reason,
                )
            )
            approved = await self.session.approver(request)
            emit(ev.ApprovalResolved(request_id=request_id, approved=approved, by="approver"))
            return approved

        return approve
