"""The agent loop. Every interface drives the agent through ``Session.run()``.

Loop: ask the model; if it called no tools, the run is complete (the model decides
when it is done — there are no post-finish passes); otherwise execute the calls
(read-only calls concurrently), append the results and ask again.

The harness speaks up only on measurable failures: limits (steps, time, cost),
repeated identical calls (3/5/8, hard stop at 20), malformed calls (unknown tool,
invalid arguments, output cut off at the token limit). No hidden checks run here.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import Any

from karox6 import __version__
from karox6.context.compaction import (
    estimate_tokens,
)
from karox6.core import events as ev
from karox6.core.compactor import Compactor
from karox6.core.config import SessionConfig as SessionConfig  # noqa: PLC0414
from karox6.core.digest import is_tool_failure
from karox6.core.hook_gate import HookGate
from karox6.core.loopguard import (
    LoopGuard,
    ProgressGuard,
    WorkspaceMonitor,
    canonical_arguments,
)
from karox6.core.memory import earlier_work
from karox6.core.messages import (
    IMAGE_TOKENS,
    Message,
    ToolCall,
    Usage,
)
from karox6.core.pictures import Pictures
from karox6.core.prompt import (
    BASE_PROMPT,
    FINAL_CHECK_PROMPT,
    _git_root,
    build_system_prompt,
    with_chat,
    without_moment,
)
from karox6.core.requests import Requests
from karox6.core.snapshot import write_snapshot
from karox6.core.store import (
    CANCELLED_RESULT,
    SessionStore,
    new_session_id,
)
from karox6.core.subagent import Subagents
from karox6.core.tool_calls import ToolCalls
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
from karox6.models import ModelInfo, model_info
from karox6.providers.base import (
    ModelResponse,
    Provider,
    ProviderError,
    is_empty,
)
from karox6.tools.base import (
    Approver,
    Tool,
    ToolContext,
    deny_all,
)
from karox6.tools.baseline import Baseline, Snapshotting
from karox6.tools.broadrun import BroadRuns
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.registry import build_tools
from karox6.tools.shell import ShellInfo, detect_shell


class Session:
    def __init__(
        self,
        config: SessionConfig,
        provider: Provider,
        *,
        approver: Approver = deny_all,
        shell: ShellInfo | None = None,
        tools: list[Tool] | None = None,
        extra_tools: list[Tool] | None = None,
        session_id: str | None = None,
        messages: list[Message] | None = None,
        usage: Usage | None = None,
        cost_usd: float = 0.0,
    ) -> None:
        self.config = config
        self.provider = provider
        self.workspace = config.workspace.resolve()
        self.shell = shell or detect_shell()
        # The parts of the loop, each with its own state:
        self.context = Compactor(self)  # how full it is, compaction
        self.requests = Requests(self)  # to the model
        self.calls = ToolCalls(self)  # of tools
        self.pictures = Pictures(self)  # which are resent
        self.gate = HookGate(self)  # the user's hooks
        self.subagents = Subagents(self)
        self.tools = [
            *(
                tools
                if tools is not None
                else build_tools(
                    self.shell,
                    apply_patch=config.apply_patch,
                    home=config.home,
                )
            ),
            *(extra_tools or []),
        ]
        self.skills: list[Any] = []
        self.git_root = _git_root(self.workspace)
        self.hooks: Any = None  # karox6.hooks.Hooks when the user or a plugin has some
        self.hook_problems: list[str] = []
        if tools is None:
            self._add_optional_tools()
            self._load_hooks()
        self.tool_map = {t.name: t for t in self.tools}
        if mcp := [t for t in self.tools if t.name.startswith("mcp__")]:
            from karox6.mcp.shelf import shelve

            if shelf := shelve(mcp):
                self.calls.shelved = {t.name for t in mcp}
                self.tools = [t for t in self.tools if t.name not in self.calls.shelved] + shelf
                self.tool_map.update((t.name, t) for t in shelf)
        self.session_id = session_id or new_session_id()
        self.store = SessionStore(config.home, self.session_id)
        self.messages: list[Message] = list(messages or [])
        self.resumed = bool(messages)
        self.usage = usage or Usage()
        self.cost_usd = cost_usd
        self.files = FileTracker(self.workspace, ignore=_inside(config.home, self.workspace))
        self.jobs = JobManager()
        self.original: Baseline | None = None  # the code before this session (final_check)
        self.snapshotting: Snapshotting | None = None  # while it is being recorded
        self._broad_runs: BroadRuns | None = None
        # awaited once, before the first tool that may change a file (the chat's /undo)
        self.before_change: Callable[[], Awaitable[None]] | None = None
        self.guard = LoopGuard(hard_stop=config.loop_hard_stop)
        self.approver = approver
        self.system_prompt = self._first_prompt()
        if self.resumed:
            self._keep_prompt(self.session_id)
        self.deadline: float | None = None  # monotonic end of the current run
        self.model_facts: tuple[str, ModelInfo] | None = None  # (model, what is known)
        if not self.resumed:
            self.store.append(
                "meta",
                session_id=self.session_id,
                version=__version__,
                model=config.model,
                provider=config.provider_name,
                workspace=str(self.workspace),
                shell=self.shell.flavor,
                system_prompt=self.system_prompt,
            )

    def _add_optional_tools(self) -> None:
        """The tools that depend on the config and on what the workspace holds."""
        config = self.config
        if config.subagents:
            from karox6.tools.agent import AgentTool

            self.tools.append(AgentTool(self.subagents.spawn))
        if config.final_check:
            from karox6.tools.finalcheck import FinalCheckTool, has_pytest

            if has_pytest(self.workspace):
                self.tools.append(FinalCheckTool())
        if config.skills:
            from karox6.skills import SkillTool, discover

            self.skills = discover(self.workspace, config.home, git_root=self.git_root)
            if any(s.kind == "skill" for s in self.skills):
                self.tools.append(SkillTool(self.skills))

    def _load_hooks(self) -> None:
        if not self.config.hooks:
            return
        from karox6.hooks import Hooks, load

        if found := load(self.config.home, self.hook_problems):
            self.hooks = Hooks(found, session_id="", workspace=self.workspace, shell=self.shell)

    def _first_prompt(self) -> str:
        config, append = self.config, self.config.system_append
        if "skill" in self.tool_map:
            from karox6.skills import listing

            append = "\n\n".join(p for p in (append, listing(self.skills)) if p)
        base = config.system_prompt
        if base is None and "final_check" in self.tool_map:
            base = FINAL_CHECK_PROMPT
        if config.chat and config.system_prompt is None:
            base = with_chat(base or BASE_PROMPT)
        return build_system_prompt(
            self.workspace,
            self.shell,
            base=base,
            append=append,
            git_root=self.git_root,
            home=config.home,
        )

    def _keep_prompt(self, session_id: str) -> None:
        """Go on with the system prompt a conversation began with when only its snapshot of
        the moment (date, git state) is another now: one changed character there and the
        provider reads the whole conversation again at the full price, and Claude drops
        the thinking of every earlier step."""
        old = SessionStore.first_prompt(self.config.home, session_id)
        if old and without_moment(old) == without_moment(self.system_prompt):
            self.system_prompt = old

    # -- public -------------------------------------------------------------------

    async def run(
        self, prompt: str, images: list[dict[str, str]] | None = None
    ) -> AsyncGenerator[ev.Event, None]:
        """Run one user turn; yields events until (and including) ``RunFinished``.
        ``images`` are pictures attached to the prompt (``core.messages.Message.images``)."""
        queue: asyncio.Queue[ev.Event | None] = asyncio.Queue()

        def emit(event: ev.Event) -> None:
            queue.put_nowait(event)

        async def produce() -> None:
            try:
                await self._drive(prompt, emit, images or [])
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(produce())
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield event
            await task
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    # -- loop ---------------------------------------------------------------------

    async def _drive(
        self, prompt: str, emit: Callable[[ev.Event], None], images: list[dict[str, str]]
    ) -> None:
        started = time.monotonic()
        self.deadline = (
            started + self.config.max_seconds if self.config.max_seconds is not None else None
        )
        self.calls.approvals = 0
        ctx = ToolContext(
            workspace=self.workspace,
            session_dir=self.store.dir,
            files=self.files,
            jobs=self.jobs,
            shell=self.shell,
            approve=self.calls.approver(emit),
            emit=emit,
            deadline=self.deadline,
        )
        if "final_check" in self.tool_map:
            if self._broad_runs is None:  # the code as the session found it, once
                self._broad_runs = BroadRuns()
                self.snapshotting = Snapshotting(self.workspace, self.store.dir, self.shell)
            ctx.original = self.original
            ctx.broad_runs = self._broad_runs
        emit(
            ev.RunStarted(
                session_id=self.session_id,
                model=self.config.model,
                provider=self.config.provider_name,
                workspace=str(self.workspace),
                version=__version__,
                resumed=self.resumed,
            )
        )
        self.guard.reset()
        self._close_dangling_calls()
        for problem in self.hook_problems:  # even when no hook could be loaded
            emit(ev.Notice(kind="hook", text=problem))
        self.hook_problems = []
        self.gate.halt = ""
        if self.hooks:
            self.hooks.session_id = self.session_id
            blocked, prompt = await self.gate.prompt(prompt, emit)
            if blocked is not None:
                emit(
                    ev.RunFinished(
                        status="error",
                        reason=blocked,
                        final_text="",
                        steps=0,
                        elapsed_s=round(time.monotonic() - started, 2),
                        usage=self.usage.to_dict(),
                        cost_usd=round(self.cost_usd, 6) if self.config.price else None,
                        session_id=self.session_id,
                    )
                )
                return
        self.append(Message("user", prompt, images=list(images)))
        turn = await self._begin_turn(ctx, emit, started)
        try:
            if self.config.memory and len(user_turns(self.messages)) == 1:
                await self._tell_memory()
            while await self._step(turn):
                pass
        except ProviderError as exc:
            turn.end("error", str(exc))
            emit(ev.ErrorEvent(code=exc.code, message=str(exc)))
        except asyncio.CancelledError:
            turn.end("cancelled", "cancelled")
            raise
        except Exception as exc:  # a bug in KaroX must still end the run cleanly
            turn.end("error", f"internal error: {type(exc).__name__}: {exc}")
            emit(ev.ErrorEvent(code="internal", message=turn.reason))
        finally:
            await self._finish_turn(turn)

    async def _tell_memory(self) -> None:
        with contextlib.suppress(Exception):  # a help, not a condition
            known = await asyncio.to_thread(
                earlier_work, self.config.home, self.workspace, self.session_id
            )
            if known:
                self.note_for_model("memory", known)

    async def _begin_turn(
        self, ctx: ToolContext, emit: Callable[[ev.Event], None], started: float
    ) -> Turn:
        turn = Turn(ctx, emit, started, self.usage.to_dict(), self.cost_usd)
        with contextlib.suppress(Exception):
            turn.start_files = await asyncio.to_thread(self._file_stamps, None)
        if self.config.progress_guard:
            monitor = WorkspaceMonitor(self.workspace, self.files.ignore, self.files.changed_files)
            start_diff_hash = await asyncio.to_thread(monitor.initialize)
            if not monitor.disabled:
                turn.monitor, turn.guard = monitor, ProgressGuard()
                turn.guard.reset(start_diff_hash, self.files.read_count, 0)
        return turn

    async def _step(self, turn: Turn) -> bool:
        """One reply of the model and the calls in it; False when the turn is over."""
        if limit := self._limit_reached(turn.steps, turn.started):
            return turn.end("limit", limit)
        await self.context.keep_below_threshold(turn.emit)
        if limit := self._limit_reached(turn.steps, turn.started):  # a checkpoint costs, too
            return turn.end("limit", limit)
        turn.steps += 1
        try:
            response = await self._reply(turn)
        except ProviderError as exc:
            if not turn.may_ask_again(exc):
                raise
            turn.empties += 1
            self.notice("empty", EMPTY_REPLY_NOTICE, turn.emit)
            return True
        if response is None:
            return turn.end("limit", f"time limit {self.config.max_seconds:.0f}s")
        self.pictures.taken.update(self.pictures.live(self.messages))
        message = response.message
        filtered = response.finish_reason == "content_filter"
        if not (filtered and is_empty(message)):
            # An empty refused reply is not kept: replaying an assistant turn with
            # no content is itself rejected by the API on the next request.
            self.append(message)
        elif self.requests.use_stand_in(turn.emit):
            return True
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
        self.requests.effort = None  # a reply came through: back to the configured effort
        if filtered:
            # The provider cut the reply: neither the final answer nor calls to run.
            turn.final_text = message.content
            self._close_dangling_calls()
            return turn.end("error", "the provider stopped the reply (content_filter)")
        if not message.tool_calls:
            turn.final_text = message.content
            return await self.gate.sends_back(turn)
        results: dict[str, ev.ToolFinished] = {}

        def record(event: ev.Event) -> None:
            if isinstance(event, ev.ToolFinished):
                results[event.call_id] = event
            turn.emit(event)

        stop = await self.calls.run(message.tool_calls, turn.ctx, record)
        if stop or self.gate.halt:
            return turn.end(*self._stopped(stop))
        await self._watch_progress(turn, message.tool_calls, results)
        return True

    async def _reply(self, turn: Turn) -> ModelResponse | None:
        """The model's reply (None: out of time). A request refused for something the
        session can change (too many pictures, pictures at all, the conversation outgrew
        what the provider accepts) is changed and sent again; a recovery may meet the
        next refusal (pictures, then the window)."""
        recoveries, overflowed = 0, False
        while True:
            try:
                return await self.requests.send(turn.steps, turn.started, turn.emit)
            except ProviderError as exc:
                if recoveries == MAX_RECOVERIES or turn.may_ask_again(exc):
                    raise
                if (
                    self.pictures.too_many(exc, turn.emit)
                    or self.pictures.refused(exc, turn.emit)
                    or self.pictures.unsupported(exc, turn.emit)
                    or self.requests.tool_refused(exc, turn.emit)
                ):
                    recovered = True  # the same request, (fewer) pictures as notes
                elif exc.code == "context_window":  # once: twice ends the run
                    recovered = not overflowed and await self.context.recover_overflow(turn.emit)
                    overflowed = True
                else:
                    recovered = turn.shrinks < MAX_SERVER_SHRINKS and (
                        self.context.shrink_for_server(exc, turn.emit)
                    )
                    turn.shrinks += recovered
                if not recovered:
                    raise
                recoveries += 1

    async def _cut_off(self, turn: Turn, response: ModelResponse) -> bool:
        """After a reply that reached the token limit: tell the model why it was cut."""
        message = response.message
        turn.truncations += 1
        if turn.truncations > 3:
            return turn.end("error", "output repeatedly cut off at the token limit")
        if message.tool_calls:
            # Calls cut mid-arguments are answered as errors below; tell the
            # model why so it does not resend the same oversized call.
            stop = await self.calls.run(message.tool_calls, turn.ctx, turn.emit)
            if stop or self.gate.halt:
                return turn.end(*self._stopped(stop))
        if not message.content.strip() and not message.tool_calls:
            self.requests.ease_effort(turn.emit)
            self.notice("truncated", THINKING_CUT_NOTICE, turn.emit)
            return True
        written = len(message.content) + sum(len(call.arguments) for call in message.tool_calls)
        spent = response.usage.output_tokens
        barely = spent >= ROOMY_REPLY and written < spent  # text: about 3 characters a token
        self.notice("truncated", BARELY_BEGUN_NOTICE if barely else TRUNCATION_NOTICE, turn.emit)
        return True

    async def _watch_progress(
        self, turn: Turn, calls: list[ToolCall], results: dict[str, ev.ToolFinished]
    ) -> None:
        """Remind the model to wrap up when its steps have led nowhere for long."""
        if turn.guard is None or turn.monitor is None:
            return
        diff_hash = await asyncio.to_thread(turn.monitor.diff_hash)
        if turn.monitor.disabled:
            turn.guard = None
            return
        from karox6.tools.shell import ShellTool

        for call in calls:
            if isinstance(self.calls.lookup(call.name), ShellTool):
                command = command_text(call.arguments)
            elif call.name in PAGE_TOOLS:  # testing a page in the browser
                command = f"{call.name} {canonical_arguments(call.arguments)}"
            else:
                continue
            result = results.get(call.id)
            if command:
                success = result is not None and not is_tool_failure(result)
                turn.guard.note_command(command, success=success)
        written = self.usage.output_tokens - turn.start_usage["output_tokens"]
        notice = turn.guard.observe(turn.steps, diff_hash, self.files.read_count, written)
        if notice is not None:
            self.notice("progress_guard", notice, turn.emit)

    async def _finish_turn(self, turn: Turn) -> None:
        self.requests.cool_down()
        if not self.config.chat:  # in a chat a dev server goes on between the turns
            with contextlib.suppress(Exception):
                await self.close()
        if self.snapshotting is not None:  # nothing was changed: the next turn takes it
            await self.snapshotting.cancel()
            self.snapshotting = self._broad_runs = None
        if self.original is not None:
            self.original.drop_tree()
        files_changed: list[str] = []
        with contextlib.suppress(Exception):
            files_changed = await asyncio.to_thread(self.files.changed_files)
        if self.config.snapshot_on_finish:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    write_snapshot,
                    self.store.dir,
                    self.workspace,
                    files_changed,
                    step=turn.steps,
                    status=turn.status,
                )
        run_files: list[str] | None = None
        with contextlib.suppress(Exception):
            now_files = await asyncio.to_thread(self._file_stamps, files_changed)
            run_files = [p for p, at in now_files.items() if turn.start_files.get(p, ...) != at]
        usage, priced = self.usage.to_dict(), bool(self.config.price)
        finished = ev.RunFinished(
            status=turn.status,
            reason=turn.reason,
            final_text=turn.final_text,
            steps=turn.steps,
            elapsed_s=round(time.monotonic() - turn.started, 2),
            usage=usage,
            cost_usd=round(self.cost_usd, 6) if priced else None,
            files_changed=files_changed,
            session_id=self.session_id,
            run_usage={k: v - turn.start_usage.get(k, 0) for k, v in usage.items()},
            run_cost_usd=round(self.cost_usd - turn.start_cost, 6) if priced else None,
            run_files=run_files,
        )
        with contextlib.suppress(Exception):
            self.store.append("event", event=finished.to_dict())
        turn.emit(finished)

    async def close(self) -> None:
        """Stop what the tools started: background jobs, the browser."""
        await self.jobs.shutdown()
        for tool in self.tools:
            if close := getattr(tool, "close", None):
                with contextlib.suppress(Exception):
                    await close()

    def _file_stamps(self, paths: list[str] | None) -> dict[str, tuple[int, int] | None]:
        """(mtime, size) of each changed file (``None``: gone), to tell which of them
        this run changed: the session's list grows over every run."""
        if paths is None:
            paths = self.files.changed_files()
        out: dict[str, tuple[int, int] | None] = {}
        for raw in paths:
            path = Path(raw) if Path(raw).is_absolute() else self.workspace / raw
            try:
                st = path.stat()
                out[raw] = (st.st_mtime_ns, st.st_size)
            except OSError:
                out[raw] = None
        return out

    def _limit_reached(self, steps: int, started: float) -> str | None:
        cfg = self.config
        if cfg.max_steps is not None and steps >= cfg.max_steps:
            return f"step limit {cfg.max_steps}"
        if cfg.max_seconds is not None and time.monotonic() - started >= cfg.max_seconds:
            return f"time limit {cfg.max_seconds:.0f}s"
        if cfg.max_cost_usd is not None and cfg.price and self.cost_usd >= cfg.max_cost_usd:
            return f"cost limit ${cfg.max_cost_usd:.2f}"
        return None

    # -- tools --------------------------------------------------------------------

    def _stopped(self, loop: str | None) -> tuple[str, str]:
        """The status and reason of a run ended after a step's calls."""
        return ("loop", loop) if loop else ("error", f"stopped by a hook: {self.gate.halt}")

    # -- hooks (karox6.hooks) ---------------------------------------------------------

    # -- context ------------------------------------------------------------------

    def take_history(
        self, messages: list[Message], usage: Usage, cost_usd: float, source: str
    ) -> None:
        """Start this (new, empty) session as a copy of another conversation: ``/fork`` and
        ``--fork``. The copy is written to this session's own log, so it resumes on its
        own; the source session stays as it was."""
        self.messages = [Message.from_dict(m.to_dict()) for m in messages]
        self.resumed = bool(self.messages)
        self.usage = Usage.from_dict(usage.to_dict())
        self.cost_usd = cost_usd
        self._keep_prompt(source)
        self.store.append("fork", source=source)
        self.store.reset(self.messages)
        self.store.append(
            "usage", step=0, usage=self.usage.to_dict(), cost_usd=cost_usd, source="fork"
        )
        self.context.input_tokens = self.context.cached_tokens = 0
        self.context.chars_since = 0

    def note_for_model(self, kind: str, text: str) -> None:
        """Add a harness note to the conversation between turns (the model reads it with
        the next request; it is not a user turn)."""
        self.append(Message("user", text, meta={"kind": kind}))

    def rewind(self, count: int) -> list[Message]:
        """Drop the conversation after its first ``count`` messages (``/undo``); the
        dropped messages are returned so that a redo can put them back."""
        count = max(min(count, len(self.messages)), 0)
        dropped = self.messages[count:]
        if dropped:
            self.messages = self.messages[:count]
            self.store.reset(self.messages)
            self.context.input_tokens = self.context.cached_tokens = 0
            self.context.chars_since = 0
        return dropped

    def extend(self, messages: list[Message]) -> None:
        """Put messages back at the end of the conversation (the redo of ``rewind``)."""
        if messages:
            self.messages = [*self.messages, *messages]
            self.store.reset(self.messages)
            self.context.input_tokens = self.context.cached_tokens = 0
            self.context.chars_since = 0

    def reread_model_facts(self) -> None:
        """models.json changed (a provider's model list was read): look the model up again."""
        self.model_facts = None

    def forget_model_state(self, *, provider_changed: bool) -> None:
        """After /model or /setup: what the session learned about the old model (its
        smaller context window, the size of the last request) does not apply to the new
        one; after a provider switch, provider-native data in the history (thinking
        signatures, encrypted reasoning items, the reasoning field's name) is dropped,
        since another API rejects or misreads it. The conversation itself stays."""
        self.context.learned_window = None
        self.context.still_big = 0
        self.model_facts = None
        self.context.input_tokens = 0
        self.context.cached_tokens = 0
        self.requests.effort = None
        if provider_changed:
            for message in self.messages:
                message.extra = {}
                for call in message.tool_calls:
                    call.extra = {}
            if self.messages:  # a resumed session must not bring it back
                self.store.reset(self.messages)

    def _close_dangling_calls(self) -> None:
        """Answer the tool calls a cancelled turn left open, so the history stays valid."""
        last = max((i for i, m in enumerate(self.messages) if m.role == "assistant"), default=-1)
        if last < 0 or not self.messages[last].tool_calls:
            return
        end = last + 1
        while end < len(self.messages) and self.messages[end].role == "tool":
            end += 1
        answered = [m.tool_call_id for m in self.messages[last + 1 : end]]
        # An API takes results only right after their calls: a note (/undo) stays behind.
        later = self.messages[end:]
        del self.messages[end:]
        for call in self.messages[last].tool_calls:
            if call.id in answered:
                answered.remove(call.id)  # (a server may use one id twice)
            else:
                self.append(
                    Message(
                        "tool",
                        CANCELLED_RESULT,
                        tool_call_id=call.id,
                        name=call.name,
                        is_error=True,
                    )
                )
        if later:
            self.messages += later
            self.store.reset(self.messages)

    def append(self, message: Message) -> None:
        self.messages.append(message)
        self.context.chars_since += (
            len(message.content)
            + len(message.reasoning or "")
            + sum(len(c.arguments) for c in message.tool_calls)
            + int(IMAGE_TOKENS * 3.5) * len(message.images)
        )
        self.store.message(message)

    def notice(
        self,
        kind: str,
        text: str,
        emit: Callable[[ev.Event], None],
    ) -> None:
        self.append(Message("user", text, meta={"kind": kind}))
        emit(ev.Notice(kind=kind, text=text))

    async def compact(
        self, emit: Callable[[ev.Event], None] | None = None, *, keep: str = ""
    ) -> list[ev.Event]:
        """Compact the conversation history on demand (the same steps as the automatic
        compaction: a model-written checkpoint, old tool output cut, the head dropped).
        ``keep``: what the user wants the checkpoint to hold in any case."""
        events: list[ev.Event] = []

        def record(event: ev.Event) -> None:
            events.append(event)
            if emit is not None:
                emit(event)

        if len(self.messages) < 3:
            return events
        self._close_dangling_calls()
        before = self.context_tokens()
        cached = self.context.cache_active()
        if not cached:
            before = self.context.prune(before, record)
        pruned = bool(events)
        msg_tokens = estimate_tokens(self.messages)
        retain = min(int(self.context.threshold() * 0.2), max(msg_tokens // 4, 1))
        # An explicit compaction has its own time budget after the previous turn ended.
        previous_deadline = self.deadline
        self.deadline = (
            time.monotonic() + self.config.max_seconds
            if self.config.max_seconds is not None
            else None
        )
        try:
            summarized = await self.context.summarize(
                before, record, retain_tokens=retain, keep=keep
            )
            out_of_time = self.deadline is not None and time.monotonic() >= self.deadline
            if not summarized and cached:
                pruned = self.context.prune(before, record) < before
            if not summarized and not pruned and not out_of_time:
                await self.context.drop_head(before, record, retain_tokens=retain)
        finally:
            self.deadline = previous_deadline
        return events

    def context_tokens(self) -> int:
        if self.context.input_tokens:
            return self.context.input_tokens + int(self.context.chars_since / 3.5)
        return estimate_tokens(self.messages, self.system_prompt)

    def model(self) -> ModelInfo:
        """What is known about the configured model (re-read after /model)."""
        name = self.config.model
        if self.model_facts is None or self.model_facts[0] != name:
            server = getattr(self.provider, "base_url", None)
            server = server if isinstance(server, str) else None
            self.model_facts = (name, model_info(name, self.config.home, server))
        return self.model_facts[1]

    def window_hint(self) -> int | None:
        """The window this session must stay under besides the configured one: what a
        context-window error taught it, or the model's known window."""
        known = [w for w in (self.context.learned_window, self.model().context_window) if w]
        return min(known) if known else None


def _inside(path: Path, workspace: Path) -> tuple[str, ...]:
    """``path`` relative to the workspace when it lies inside it (else nothing)."""
    try:
        return (path.resolve().relative_to(workspace).as_posix(),)
    except ValueError:
        return ()
