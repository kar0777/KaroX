"""The agent loop of one turn: ask the model, run the calls it made, ask again."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from karox6 import __version__
from karox6.core import events as ev
from karox6.core.digest import is_tool_failure
from karox6.core.loopguard import ProgressGuard, canonical_arguments
from karox6.core.memory import earlier_work
from karox6.core.messages import Message, ToolCall
from karox6.core.turn import (
    BARELY_BEGUN_NOTICE,
    EMPTY_REPLY_NOTICE,
    MAX_RECOVERIES,
    MAX_SERVER_SHRINKS,
    PAGE_TOOLS,
    ROOMY_REPLY,
    THINKING_CUT_NOTICE,
    TRUNCATION_NOTICE,
    Turn,
    command_text,
    user_turns,
)
from karox6.core.workspace_state import WorkspaceMonitor
from karox6.providers.base import ModelResponse, ProviderError, is_empty
from karox6.tools.base import ToolContext
from karox6.tools.baseline import Snapshotting
from karox6.tools.broadrun import BroadRuns

if TYPE_CHECKING:
    from karox6.core.session import Session


class Loop:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.broad_runs: BroadRuns | None = None

    async def drive(
        self, prompt: str, emit: Callable[[ev.Event], None], images: list[dict[str, str]]
    ) -> None:
        session = self.session
        started = time.monotonic()
        session.deadline = (
            started + session.config.max_seconds if session.config.max_seconds is not None else None
        )
        session.calls.approvals = 0
        ctx = ToolContext(
            workspace=session.workspace,
            session_dir=session.store.dir,
            files=session.files,
            jobs=session.jobs,
            shell=session.shell,
            approve=session.calls.approver(emit),
            emit=emit,
            deadline=session.deadline,
        )
        if "final_check" in session.tool_map:
            if self.broad_runs is None:  # the code as the session found it, once
                self.broad_runs = BroadRuns()
                session.snapshotting = Snapshotting(
                    session.workspace, session.store.dir, session.shell
                )
            ctx.original = session.original
            ctx.broad_runs, ctx.later = self.broad_runs, session.later
        emit(
            ev.RunStarted(
                session_id=session.session_id,
                model=session.config.model,
                provider=session.config.provider_name,
                workspace=str(session.workspace),
                version=__version__,
                resumed=session.resumed,
            )
        )
        session.guard.reset()
        session._close_dangling_calls()
        for problem in session.hook_problems:  # even when no hook could be loaded
            emit(ev.Notice(kind="hook", text=problem))
        session.hook_problems = []
        session.gate.halt = ""
        if session.hooks:
            session.hooks.session_id = session.session_id
            blocked, prompt = await session.gate.prompt(prompt, emit)
            if blocked is not None:
                emit(
                    ev.RunFinished(
                        status="error",
                        reason=blocked,
                        final_text="",
                        steps=0,
                        elapsed_s=round(time.monotonic() - started, 2),
                        usage=session.usage.to_dict(),
                        cost_usd=round(session.cost_usd, 6) if session.config.price else None,
                        session_id=session.session_id,
                    )
                )
                return
        session.append(Message("user", prompt, images=list(images)))
        turn = await self._begin_turn(ctx, emit, started)
        try:
            if session.config.memory and len(user_turns(session.messages)) == 1:
                await self._tell_memory()
            while await self._step(turn):
                pass
            if turn.status != "completed":
                await session.review.outlives(turn, turn.reason)
        except ProviderError as exc:
            if not await session.review.outlives(turn, str(exc)):
                turn.end("error", str(exc))
                emit(ev.ErrorEvent(code=exc.code, message=str(exc)))
        except asyncio.CancelledError:
            turn.end("cancelled", "cancelled")
            raise
        except Exception as exc:  # a bug in KaroX must still end the run cleanly
            turn.end("error", f"internal error: {type(exc).__name__}: {exc}")
            emit(ev.ErrorEvent(code="internal", message=turn.reason))
        finally:
            await session.ending.finish(turn)

    async def _tell_memory(self) -> None:
        session = self.session
        with contextlib.suppress(Exception):  # a help, not a condition
            known = await asyncio.to_thread(
                earlier_work, session.config.home, session.workspace, session.session_id
            )
            if known:
                session.note_for_model("memory", known)

    async def _begin_turn(
        self, ctx: ToolContext, emit: Callable[[ev.Event], None], started: float
    ) -> Turn:
        session = self.session
        session.review.begin()
        turn = Turn(ctx, emit, started, session.usage.to_dict(), session.cost_usd)
        with contextlib.suppress(Exception):
            turn.start_files = await asyncio.to_thread(session.ending.file_stamps, None)
        if session.config.progress_guard:
            monitor = WorkspaceMonitor(
                session.workspace, session.files.ignore, session.files.changed_files
            )
            start_diff_hash = await asyncio.to_thread(monitor.initialize)
            if not monitor.disabled:
                turn.monitor, turn.guard = monitor, ProgressGuard()
                turn.guard.reset(start_diff_hash, session.files.read_count, 0)
        return turn

    async def _step(self, turn: Turn) -> bool:
        """One reply of the model and the calls in it; False when the turn is over."""
        session = self.session
        if limit := self.limit_reached(turn.steps, turn.started):
            return turn.end("limit", limit)
        await session.context.keep_below_threshold(turn.emit)
        if limit := self.limit_reached(turn.steps, turn.started):  # a checkpoint costs, too
            return turn.end("limit", limit)
        turn.steps += 1
        try:
            response = await self._reply(turn)
        except ProviderError as exc:
            if not turn.may_ask_again(exc):
                raise
            turn.empties += 1
            session.notice("empty", EMPTY_REPLY_NOTICE, turn.emit)
            return True
        if response is None:
            return turn.end("limit", f"time limit {session.config.max_seconds:.0f}s")
        session.pictures.taken.update(session.pictures.live(session.messages))
        message = response.message
        filtered = response.finish_reason == "content_filter"
        if not (filtered and is_empty(message)):
            # An empty refused reply is not kept: replaying an assistant turn with
            # no content is itself rejected by the API on the next request.
            session.append(message)
        elif session.requests.use_stand_in(turn.emit):
            return True
        if tip := getattr(session.provider, "tip", ""):  # a local server with a tiny window
            session.provider.tip = ""  # type: ignore[attr-defined]
            turn.emit(ev.Notice(kind="window", text=tip))
        turn.emit(
            ev.AssistantMessage(
                step=turn.steps,
                text=message.content,
                tool_calls=[c.to_dict() for c in message.tool_calls],
                finish_reason=response.finish_reason,
            )
        )
        if response.finish_reason == "length":
            return await self._cut_off(turn, response)
        turn.truncations = 0  # the limit is on consecutive cut-off replies
        session.requests.effort = None  # a reply came through: back to the configured effort
        if filtered:
            # The provider cut the reply: neither the final answer nor calls to run.
            turn.final_text = message.content
            session._close_dangling_calls()
            return turn.end("error", "the provider stopped the reply (content_filter)")
        if not message.tool_calls:
            turn.final_text = message.content
            return await session.gate.sends_back(turn) or await session.review.sends_back(turn)
        results: dict[str, ev.ToolFinished] = {}

        def record(event: ev.Event) -> None:
            if isinstance(event, ev.ToolFinished):
                results[event.call_id] = event
            turn.emit(event)

        stop = await session.calls.run(message.tool_calls, turn.ctx, record)
        if stop or session.gate.halt:
            return turn.end(*self._stopped(stop))
        await self._watch_progress(turn, message.tool_calls, results)
        return True

    async def _reply(self, turn: Turn) -> ModelResponse | None:
        """The model's reply (None: out of time). A request refused for something the
        session can change (too many pictures, pictures at all, the conversation outgrew
        what the provider accepts) is changed and sent again; a recovery may meet the
        next refusal (pictures, then the window)."""
        session = self.session
        recoveries, overflowed = 0, False
        while True:
            try:
                return await session.requests.send(turn.steps, turn.started, turn.emit)
            except ProviderError as exc:
                if recoveries == MAX_RECOVERIES or turn.may_ask_again(exc):
                    raise
                if (
                    session.pictures.too_many(exc, turn.emit)
                    or session.pictures.refused(exc, turn.emit)
                    or session.pictures.unsupported(exc, turn.emit)
                    or session.requests.tool_refused(exc, turn.emit)
                ):
                    recovered = True  # the same request, (fewer) pictures as notes
                elif exc.code == "context_window":  # once: twice ends the run
                    recovered = not overflowed and await session.context.recover_overflow(turn.emit)
                    overflowed = True
                else:
                    recovered = turn.shrinks < MAX_SERVER_SHRINKS and (
                        session.context.shrink_for_server(exc, turn.emit)
                    )
                    turn.shrinks += recovered
                if not recovered:
                    raise
                recoveries += 1

    async def _cut_off(self, turn: Turn, response: ModelResponse) -> bool:
        """After a reply that reached the token limit: tell the model why it was cut."""
        session = self.session
        message = response.message
        turn.truncations += 1
        if turn.truncations > 3:
            return turn.end("error", "output repeatedly cut off at the token limit")
        if message.tool_calls:
            # Calls cut mid-arguments are answered as errors below; tell the
            # model why so it does not resend the same oversized call.
            stop = await session.calls.run(message.tool_calls, turn.ctx, turn.emit)
            if stop or session.gate.halt:
                return turn.end(*self._stopped(stop))
        if not message.content.strip() and not message.tool_calls:
            session.requests.ease_effort(turn.emit)
            session.notice("truncated", THINKING_CUT_NOTICE, turn.emit)
            return True
        written = len(message.content) + sum(len(call.arguments) for call in message.tool_calls)
        spent = response.usage.output_tokens
        barely = spent >= ROOMY_REPLY and written < spent  # text: about 3 characters a token
        session.notice("truncated", BARELY_BEGUN_NOTICE if barely else TRUNCATION_NOTICE, turn.emit)
        return True

    async def _watch_progress(
        self, turn: Turn, calls: list[ToolCall], results: dict[str, ev.ToolFinished]
    ) -> None:
        """Remind the model to wrap up when its steps have led nowhere for long."""
        session = self.session
        if turn.guard is None or turn.monitor is None:
            return
        diff_hash = await asyncio.to_thread(turn.monitor.diff_hash)
        if turn.monitor.disabled:
            turn.guard = None
            return
        from karox6.tools.shell import ShellTool

        for call in calls:
            if isinstance(session.calls.lookup(call.name), ShellTool):
                command = command_text(call.arguments)
            elif call.name in PAGE_TOOLS:  # testing a page in the browser
                command = f"{call.name} {canonical_arguments(call.arguments)}"
            else:
                continue
            result = results.get(call.id)
            if command:
                success = result is not None and not is_tool_failure(result)
                turn.guard.note_command(command, success=success)
        written = session.usage.output_tokens - turn.start_usage["output_tokens"]
        notice = turn.guard.observe(turn.steps, diff_hash, session.files.read_count, written)
        if notice is not None:
            session.notice("progress_guard", notice, turn.emit)

    def limit_reached(self, steps: int, started: float) -> str | None:
        cfg = self.session.config
        if cfg.max_steps is not None and steps >= cfg.max_steps:
            return f"step limit {cfg.max_steps}"
        if cfg.max_seconds is not None and time.monotonic() - started >= cfg.max_seconds:
            return f"time limit {cfg.max_seconds:.0f}s"
        if cfg.max_cost_usd is not None and cfg.price and self.session.cost_usd >= cfg.max_cost_usd:
            return f"cost limit ${cfg.max_cost_usd:.2f}"
        return None

    def _stopped(self, loop: str | None) -> tuple[str, str]:
        """The status and reason of a run ended after a step's calls."""
        return ("loop", loop) if loop else ("error", f"stopped by a hook: {self.session.gate.halt}")
