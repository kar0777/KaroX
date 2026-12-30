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
import json
import re
import shutil
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from karox6 import __version__
from karox6.context.compaction import (
    COMPACTION_INSTRUCTION,
    checkpoint_message,
    estimate_tokens,
    prune_tool_results,
    split_for_summary,
)
from karox6.context.fold import fold
from karox6.context.spill import limit_output
from karox6.core import events as ev
from karox6.core.config import SessionConfig as SessionConfig  # noqa: PLC0414
from karox6.core.digest import is_tool_failure
from karox6.core.loopguard import (
    LoopGuard,
    ProgressGuard,
    WorkspaceMonitor,
    canonical_arguments,
)
from karox6.core.memory import earlier_work
from karox6.core.messages import (
    IMAGE_TOKENS,
    IMAGE_TYPES,
    Message,
    ToolCall,
    Usage,
    image_note,
)
from karox6.core.prompt import (
    BASE_PROMPT,
    FINAL_CHECK_PROMPT,
    _git_root,
    build_system_prompt,
    with_chat,
    without_moment,
)
from karox6.core.rules import nested_instructions, touched
from karox6.core.snapshot import write_snapshot
from karox6.core.store import (
    CANCELLED_RESULT,
    SessionStore,
    new_session_id,
)
from karox6.effort import (
    UNIVERSAL_EFFORTS,
    EffortFamily,
    configured_efforts,
    default_effort,
    family_for_model,
)
from karox6.models import ModelInfo, bad_picture, image_limit, model_info, rejects_images, remember
from karox6.providers.base import (
    UNAVAILABLE_STATUSES,
    Delta,
    ModelRequest,
    ModelResponse,
    Provider,
    ProviderError,
    ToolSpec,
    complete_with_retry,
    is_empty,
)
from karox6.tools.base import (
    ApprovalRequest,
    Approver,
    Tool,
    ToolArgsError,
    ToolContext,
    ToolResult,
    deny_all,
    parse_arguments,
)
from karox6.tools.baseline import Baseline, Snapshotting
from karox6.tools.broadrun import BroadRuns
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.registry import build_tools
from karox6.tools.shell import ShellInfo, detect_shell

GENERIC_TOOL_CAP = 60_000
WARM_EVERY_S = 270.0  # a cache entry of Claude lives 300 s
MAX_WARM = 12  # about an hour
SUBAGENT_MAX_STEPS = 40
SUBAGENT_MAX_SECONDS = 900.0
TRUNCATION_NOTICE = (
    "Your previous response was cut off at the output token limit before it was complete. "
    "Continue from where it stopped. Keep each response shorter: split large file contents "
    "into several smaller write or edit calls."
)
# The whole output limit went to reasoning: nothing was said and no tool was called. The
# model cannot know that (it only sees its own thoughts end), and "write shorter" misleads
# it: tell it what happened and that the analysis is to be used, not started again. In
# gtrio2 (replies capped at 8192 tokens) such steps held half of KaroX's reasoning tokens.
THINKING_CUT_NOTICE = (
    "Your previous reply was cut off at the output token limit while you were still "
    "thinking: no answer and no tool call reached me. Do not start the analysis over. Use "
    "what you have already worked out, decide on the next single action, and take it now "
    "with a tool call (or give your answer). Keep your thinking for this step brief."
)
# The same with the call just begun (haiku-pages1: three of four cuts, 60 characters of a
# write after 64,000 tokens). "Split the file" made the model write a page that fits a
# reply in six pieces.
BARELY_BEGUN_NOTICE = (
    "Your previous response was cut off at the output token limit: nearly all of it went to "
    "thinking, and what you were writing had only begun. Do not start the analysis over. Use "
    "what you have already worked out and write it now, whole: this response has the full "
    "limit again, so a file does not need to be split."
)
ROOMY_REPLY = 20_000  # output tokens: a limit this high holds a whole file
# Asked for after a reply that was all reasoning: one step lower than the configured effort.
EASIER_EFFORT = {"max": "high", "xhigh": "high", "high": "medium", "medium": "low"}
# An empty reply (reasoning only, no text and no tool call) repeats when the same request
# is sent again: some providers cache identical requests and replay the empty answer
# (gtrio2: 11 of 24 KaroX runs died this way on Dahl while the retries came back in ~1 s
# with the same tokens). The notice changes the request and tells the model what is missing.
EMPTY_REPLY_NOTICE = (
    "Your previous reply was empty: no text and no tool call reached me. Continue the task "
    "now: call the next tool you need, or give your final answer if you are done."
)
MAX_EMPTY_REPLIES = 3  # per run; after that the run ends with the provider's error
MAX_STOP_BLOCKS = 3  # a Stop hook may send the model back this many times per run
# A request refused for a tool in it: Anthropic "tools.12.custom.input_schema: ...", OpenAI
# "Invalid schema for function 'x'", Gemini "...function_declarations[3]...", or nothing but
# "Request contains an invalid argument."
_TOOL_REFUSED = re.compile(
    r"input_schema|function_declarations|functionDeclarations|schema for function"
    r"|\btools?\b[^a-z]{0,20}(?:\d|function|custom|param)|contains an invalid argument",
    re.IGNORECASE,
)
_TOOL_NUMBER = re.compile(r"(?:tools\.|(?:function_declarations|functionDeclarations)\[)(\d+)")
MAX_RECOVERIES = 3  # refusals the session fixes and resends, per step
MAX_SERVER_SHRINKS = 2  # per run: requests cut down after a server error on every retry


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
        self._git_root = _git_root(self.workspace)
        self.hooks: Any = None  # karox6.hooks.Hooks when the user or a plugin has some
        self.hook_problems: list[str] = []
        if tools is None:
            self._add_optional_tools()
            self._load_hooks()
        self._session_started = False
        # pictures no longer resent, and why (_recent_pictures, _picture_refused)
        self._retired_pictures: dict[str, str] = {}
        self._taken_pictures: set[str] = set()  # were in a request the provider answered
        self._picture_cap = MAX_LIVE_PICTURES  # lowered when a provider says fewer
        self._start_context: list[str] = []  # SessionStart's, until a prompt is accepted
        self._hook_halt = ""  # a hook said {"continue": false}: why
        self._approvals = 0  # questions to the user in this run
        self._subagents = 0
        self._ran: dict[int, str] = {}  # id(call) -> result of a tool whose hook was stopped
        self._tool_map = {t.name: t for t in self.tools}
        self._shelved: set[str] = set()  # tools the model sees by name only (mcp.shelf)
        self._loose: set[str] = set()  # their schema is told in words (_tool_refused)
        self._brief = {"desktop"} if _has_pages(self.workspace) else set(BRIEF)
        if mcp := [t for t in self.tools if t.name.startswith("mcp__")]:
            from karox6.mcp.shelf import shelve

            if shelf := shelve(mcp):
                self._shelved = {t.name for t in mcp}
                self.tools = [t for t in self.tools if t.name not in self._shelved] + shelf
                self._tool_map.update((t.name, t) for t in shelf)
        self.session_id = session_id or new_session_id()
        self.store = SessionStore(config.home, self.session_id)
        self.messages: list[Message] = list(messages or [])
        self.resumed = bool(messages)
        self.usage = usage or Usage()
        self.cost_usd = cost_usd
        self.files = FileTracker(self.workspace, ignore=_inside(config.home, self.workspace))
        self.jobs = JobManager()
        self._original: Baseline | None = None  # the code before this session (final_check)
        self._snapshotting: Snapshotting | None = None  # while it is being recorded
        self._broad_runs: BroadRuns | None = None
        # awaited once, before the first tool that may change a file (the chat's /undo)
        self.before_change: Callable[[], Awaitable[None]] | None = None
        self.guard = LoopGuard(hard_stop=config.loop_hard_stop)
        self.approver = approver
        self.system_prompt = self._first_prompt()
        if self.resumed:
            self._keep_prompt(self.session_id)
        self._last_input_tokens = 0
        self._last_cached_tokens = 0  # of the last request that measured the context
        self._chars_since_measure = 0
        self._warmer: asyncio.Task[None] | None = None  # keeps the prompt cache (_keep_warm)
        self._effort: str | None = None  # eased reasoning effort after an all-thinking cut
        self._deadline: float | None = None  # monotonic end of the current run
        self._learned_window: int | None = None  # from a context-window error
        self._still_big = 0  # tokens left by a compaction that could not get under the threshold
        self._stand_in: tuple[str, str] | None = None  # (configured model, the one asked instead)
        self._model_facts: tuple[str, ModelInfo] | None = None  # (model, what is known)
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

            self.tools.append(AgentTool(self._spawn_subagent))
        if config.final_check:
            from karox6.tools.finalcheck import FinalCheckTool, has_pytest

            if has_pytest(self.workspace):
                self.tools.append(FinalCheckTool())
        if config.skills:
            from karox6.skills import SkillTool, discover

            self.skills = discover(self.workspace, config.home, git_root=self._git_root)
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
        if "skill" in self._tool_map:
            from karox6.skills import listing

            append = "\n\n".join(p for p in (append, listing(self.skills)) if p)
        base = config.system_prompt
        if base is None and "final_check" in self._tool_map:
            base = FINAL_CHECK_PROMPT
        if config.chat and config.system_prompt is None:
            base = with_chat(base or BASE_PROMPT)
        return build_system_prompt(
            self.workspace,
            self.shell,
            base=base,
            append=append,
            git_root=self._git_root,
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
        self._deadline = (
            started + self.config.max_seconds if self.config.max_seconds is not None else None
        )
        self._approvals = 0
        ctx = ToolContext(
            workspace=self.workspace,
            session_dir=self.store.dir,
            files=self.files,
            jobs=self.jobs,
            shell=self.shell,
            approve=self._make_approver(emit),
            emit=emit,
            deadline=self._deadline,
        )
        if "final_check" in self._tool_map:
            if self._broad_runs is None:  # the code as the session found it, once
                self._broad_runs = BroadRuns()
                self._snapshotting = Snapshotting(self.workspace, self.store.dir, self.shell)
            ctx.original = self._original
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
        self._hook_halt = ""
        if self.hooks:
            self.hooks.session_id = self.session_id
            blocked, prompt = await self._prompt_hooks(prompt, emit)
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
        self._append(Message("user", prompt, images=list(images)))
        first = len(_user_turns(self.messages)) == 1
        if self.config.memory and first:
            with contextlib.suppress(Exception):  # a help, not a condition
                known = await asyncio.to_thread(
                    earlier_work, self.config.home, self.workspace, self.session_id
                )
                if known:
                    self.note_for_model("memory", known)
        turn = await self._begin_turn(ctx, emit, started)
        try:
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

    async def _begin_turn(
        self, ctx: ToolContext, emit: Callable[[ev.Event], None], started: float
    ) -> _Turn:
        turn = _Turn(ctx, emit, started, self.usage.to_dict(), self.cost_usd)
        with contextlib.suppress(Exception):
            turn.start_files = await asyncio.to_thread(self._file_stamps, None)
        if self.config.progress_guard:
            monitor = WorkspaceMonitor(self.workspace, self.files.ignore, self.files.changed_files)
            start_diff_hash = await asyncio.to_thread(monitor.initialize)
            if not monitor.disabled:
                turn.monitor, turn.guard = monitor, ProgressGuard()
                turn.guard.reset(start_diff_hash, self.files.read_count, 0)
        return turn

    async def _step(self, turn: _Turn) -> bool:
        """One reply of the model and the calls in it; False when the turn is over."""
        if limit := self._limit_reached(turn.steps, turn.started):
            return turn.end("limit", limit)
        await self._maybe_compact(turn.emit)
        if limit := self._limit_reached(turn.steps, turn.started):  # a checkpoint costs, too
            return turn.end("limit", limit)
        turn.steps += 1
        try:
            response = await self._reply(turn)
        except ProviderError as exc:
            if not turn.may_ask_again(exc):
                raise
            turn.empties += 1
            self._notice("empty", EMPTY_REPLY_NOTICE, turn.emit)
            return True
        if response is None:
            return turn.end("limit", f"time limit {self.config.max_seconds:.0f}s")
        self._taken_pictures.update(self._live_pictures(self.messages))
        message = response.message
        filtered = response.finish_reason == "content_filter"
        if not (filtered and is_empty(message)):
            # An empty refused reply is not kept: replaying an assistant turn with
            # no content is itself rejected by the API on the next request.
            self._append(message)
        elif self._use_stand_in(turn.emit):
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
        self._effort = None  # a reply came through: back to the configured effort
        if filtered:
            # The provider cut the reply: neither the final answer nor calls to run.
            turn.final_text = message.content
            self._close_dangling_calls()
            return turn.end("error", "the provider stopped the reply (content_filter)")
        if not message.tool_calls:
            turn.final_text = message.content
            return await self._sent_back(turn)
        results: dict[str, ev.ToolFinished] = {}

        def record(event: ev.Event) -> None:
            if isinstance(event, ev.ToolFinished):
                results[event.call_id] = event
            turn.emit(event)

        stop = await self._run_calls(message.tool_calls, turn.ctx, record)
        if stop or self._hook_halt:
            return turn.end(*self._stopped(stop))
        await self._watch_progress(turn, message.tool_calls, results)
        return True

    async def _reply(self, turn: _Turn) -> ModelResponse | None:
        """The model's reply (None: out of time). A request refused for something the
        session can change (too many pictures, pictures at all, the conversation outgrew
        what the provider accepts) is changed and sent again; a recovery may meet the
        next refusal (pictures, then the window)."""
        recoveries, overflowed = 0, False
        while True:
            try:
                return await self._call_model(turn.steps, turn.started, turn.emit)
            except ProviderError as exc:
                if recoveries == MAX_RECOVERIES or turn.may_ask_again(exc):
                    raise
                if (
                    self._too_many_pictures(exc, turn.emit)
                    or self._picture_refused(exc, turn.emit)
                    or self._images_refused(exc, turn.emit)
                    or self._tool_refused(exc, turn.emit)
                ):
                    recovered = True  # the same request, (fewer) pictures as notes
                elif exc.code == "context_window":  # once: twice ends the run
                    recovered = not overflowed and await self._recover_overflow(turn.emit)
                    overflowed = True
                else:
                    recovered = turn.shrinks < MAX_SERVER_SHRINKS and (
                        self._shrink_for_server(exc, turn.emit)
                    )
                    turn.shrinks += recovered
                if not recovered:
                    raise
                recoveries += 1

    async def _cut_off(self, turn: _Turn, response: ModelResponse) -> bool:
        """After a reply that reached the token limit: tell the model why it was cut."""
        message = response.message
        turn.truncations += 1
        if turn.truncations > 3:
            return turn.end("error", "output repeatedly cut off at the token limit")
        if message.tool_calls:
            # Calls cut mid-arguments are answered as errors below; tell the
            # model why so it does not resend the same oversized call.
            stop = await self._run_calls(message.tool_calls, turn.ctx, turn.emit)
            if stop or self._hook_halt:
                return turn.end(*self._stopped(stop))
        if not message.content.strip() and not message.tool_calls:
            self._ease_effort(turn.emit)
            self._notice("truncated", THINKING_CUT_NOTICE, turn.emit)
            return True
        written = len(message.content) + sum(len(call.arguments) for call in message.tool_calls)
        spent = response.usage.output_tokens
        barely = spent >= ROOMY_REPLY and written < spent  # text: about 3 characters a token
        self._notice("truncated", BARELY_BEGUN_NOTICE if barely else TRUNCATION_NOTICE, turn.emit)
        return True

    async def _sent_back(self, turn: _Turn) -> bool:
        """Whether a Stop hook sends the model back to work after its final answer."""
        hooks = self.hooks
        if not hooks or not hooks.has("Stop") or self._hook_halt:
            return False
        if turn.stop_blocks >= MAX_STOP_BLOCKS:
            return False
        asked = {
            "stop_hook_active": turn.stop_blocks > 0,
            "last_assistant_message": turn.final_text,
        }
        outcome = await hooks.run("Stop", asked)
        self._hook_warnings(outcome, turn.emit)
        if not outcome.block or outcome.halt:
            return False
        turn.stop_blocks += 1
        why = outcome.reason or "(no reason given)"
        self._notice("hook", f"A Stop hook says the task is not finished yet: {why}", turn.emit)
        turn.final_text = ""
        return True

    async def _watch_progress(
        self, turn: _Turn, calls: list[ToolCall], results: dict[str, ev.ToolFinished]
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
            if isinstance(self._lookup(call.name), ShellTool):
                command = _command_text(call.arguments)
            elif call.name in _PAGE_TOOLS:  # testing a page in the browser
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
            self._notice("progress_guard", notice, turn.emit)

    async def _finish_turn(self, turn: _Turn) -> None:
        self._cool_down()
        if not self.config.chat:  # in a chat a dev server goes on between the turns
            with contextlib.suppress(Exception):
                await self.close()
        if self._snapshotting is not None:  # nothing was changed: the next turn takes it
            await self._snapshotting.cancel()
            self._snapshotting = self._broad_runs = None
        if self._original is not None:
            self._original.drop_tree()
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

    async def _call_model(
        self,
        step: int,
        started: float,
        emit: Callable[[ev.Event], None],
    ) -> ModelResponse | None:
        # Claude ties its thinking to the unchanged history, and writing to its cache is dear.
        may_fold = self.config.fold and "claude" not in self.config.model.lower()
        if may_fold and (saved := fold(self.messages, self.store.dir / "spill")):
            self._chars_since_measure -= saved
            self.store.append("fold", chars=saved)
        request = self._request()
        self._keep_warm(step, request, emit)
        timing = _CallTiming()

        def on_delta(delta: Delta) -> None:
            timing.delta()
            if self.config.stream_deltas:
                emit(
                    ev.TextDelta(delta.text)
                    if delta.kind == "text"
                    else ev.ReasoningDelta(delta.text)
                )

        def on_retry(attempt: int, delay: float, exc: ProviderError) -> None:
            timing.retry(delay)
            self._account_failed(step, exc, emit)
            emit(ev.Retry(attempt=attempt, delay_s=round(delay, 2), error=str(exc)))

        call = complete_with_retry(
            self.provider, request, on_delta, self.config.retry, on_retry=on_retry
        )
        try:
            if self.config.max_seconds is None:
                response = await call
            else:
                remaining = self.config.max_seconds - (time.monotonic() - started)
                response = await asyncio.wait_for(call, max(remaining, 1.0))
        except TimeoutError:
            return None
        except ProviderError as exc:
            self._account_failed(step, exc, emit)
            raise
        self._account(step, response, emit, timing=timing)
        return response

    def _account_failed(
        self, step: int, exc: ProviderError, emit: Callable[[ev.Event], None]
    ) -> None:
        """An empty reply is paid for like any other (its thinking may be long)."""
        if exc.usage is not None:
            nothing = ModelResponse(Message("assistant", ""), exc.usage, "empty")
            self._account(step, nothing, emit, measures_context=False)

    def _keep_warm(
        self, step: int, request: ModelRequest, emit: Callable[[ev.Event], None]
    ) -> None:
        """Until the next request, keep the provider's cache of this one alive: Claude's
        lives five minutes from the start of a request, and after a longer reply or
        command the whole conversation was written to it again (3.4 % of the price of 81
        recorded Sonnet sessions; the reads that prevent it cost 0.2 %)."""
        self._cool_down()
        ask = getattr(self.provider, "keep_warm", None)
        if ask is None or request.pauses:
            return

        async def warm() -> None:
            for _ in range(MAX_WARM):
                await asyncio.sleep(WARM_EVERY_S)
                usage = await ask(request)
                if usage is None:
                    return
                kept = ModelResponse(Message("assistant", ""), usage, "keep_warm")
                self._account(step, kept, emit, measures_context=False)
                if usage.cached_tokens < usage.input_tokens // 2:
                    return  # it was not in the cache: this server keeps none, or not as long

        self._warmer = asyncio.create_task(warm())

    def _cool_down(self) -> None:
        if self._warmer is not None:
            self._warmer.cancel()
            self._warmer = None

    def _account(
        self,
        step: int,
        response: ModelResponse,
        emit: Callable[[ev.Event], None],
        *,
        measures_context: bool = True,
        timing: _CallTiming | None = None,
    ) -> None:
        usage = response.usage
        times = timing.done() if timing is not None else {}
        usage.requests = max(usage.requests, 1)
        self.usage.add(usage)
        cost = self.config.price.cost(usage) if self.config.price else None
        if cost is not None:
            self.cost_usd += cost
        if measures_context:
            # A summary call sends only part of the history: its input size is not the
            # conversation's. The reply itself is counted when it is appended.
            self._last_input_tokens = usage.input_tokens
            self._last_cached_tokens = usage.cached_tokens
            self._chars_since_measure = 0
        self.store.append(
            "usage",
            step=step,
            usage=usage.to_dict(),
            cost_usd=cost,
            finish_reason=response.finish_reason,
            **times,
            **({"provider": response.provider_notes} if response.provider_notes else {}),
        )
        emit(
            ev.UsageUpdate(
                step=step,
                usage=usage.to_dict(),
                total=self.usage.to_dict(),
                cost_usd=round(cost, 6) if cost is not None else None,
                total_cost_usd=round(self.cost_usd, 6) if self.config.price else None,
                finish_reason=response.finish_reason or "",
                flagged=response.flagged,
                **times,
            )
        )

    def _wire(self, messages: list[Message]) -> list[Message]:
        """The conversation as it is sent: replayed reasoning, and pictures only as many
        as go (none for a blind model, the newest otherwise, tool pictures after their
        results). Pictures from tool results go to every model not known to refuse them:
        a provider that refuses is remembered (_images_refused) and the request goes
        again without them, while withholding them blinds a model that sees."""
        messages = self._replay_view(messages)
        if self.model().vision is False:
            return _without_images(messages)
        return _tool_pictures(self._recent_pictures(messages))

    def _effort_family(self) -> EffortFamily | None:
        base_url = getattr(self.provider, "base_url", None)
        return family_for_model(self.config.model, base_url)

    def _effort_is_canonical(self, effort: str) -> bool:
        configured = configured_efforts(self.config.model_efforts, self.config.model)
        if configured is not None:
            return effort in configured
        family = self._effort_family()
        if family is None:
            return True
        return effort in family.native_levels or family.mapping.get(effort) == effort

    def _request(self) -> ModelRequest:
        messages = self._wire(self.messages)
        effort = self._effort or self.config.reasoning_effort
        model = self._asked_model()
        if model != self.config.model and not effort:
            # the stand-in's own default may be another one: keep what the user had
            usual = default_effort(self.config.model, getattr(self.provider, "base_url", None))
            effort = usual if usual != "default" else None
        return ModelRequest(
            model=model,
            system=self.system_prompt,
            messages=messages,
            tools=[self._tool_spec(t) for t in self.tools],
            max_output_tokens=self.config.max_output_tokens,
            temperature=self.config.temperature,
            reasoning_effort=effort,
            extra_body=dict(self.config.extra_body),
            effort_is_canonical=self._effort_is_canonical(effort) if effort else True,
            pauses=self.config.chat,
            cache_key=self.session_id,
        )

    def _tool_spec(self, tool: Tool) -> ToolSpec:
        if tool.name in self._brief:
            return ToolSpec(tool.name, BRIEF[tool.name] + HOW, {"type": "object", "properties": {}})
        if tool.name not in self._loose:
            return ToolSpec(tool.name, tool.description, tool.parameters)
        schema = json.dumps(tool.parameters, ensure_ascii=False, separators=(",", ":"))[:4_000]
        about = f"{tool.description[:2_000]}\nIts arguments, as JSON Schema: {schema}"
        return ToolSpec(tool.name, about, {"type": "object", "properties": {}})

    def _asked_model(self) -> str:
        """The configured model, or its stand-in once it declined this conversation."""
        if self._stand_in and self._stand_in[0] == self.config.model:
            return self._stand_in[1]
        return self.config.model

    def _use_stand_in(self, emit: Callable[[ev.Event], None]) -> bool:
        """A safeguard of the model declined the request (Claude 5.5 and later do so for
        some harmless biology and security work): go on with the model its maker names for
        that, for the rest of the session, instead of ending the run without an answer."""
        declined = self._asked_model()
        stand_in = getattr(self.provider, "stand_in", None)
        model = stand_in(declined) if callable(stand_in) else None
        if not model:
            return False
        self._stand_in = (self.config.model, model)
        emit(
            ev.Notice(
                kind="stand_in",
                text=f"{declined} declined this request (a safeguard of the provider): "
                f"going on with {model}",
            )
        )
        return True

    def _live_pictures(self, messages: list[Message]) -> list[str]:
        paths = [str(image.get("path")) for m in messages for image in m.images]
        return [path for path in paths if path not in self._retired_pictures]

    def _recent_pictures(self, messages: list[Message]) -> list[Message]:
        """Only the newest pictures go out again: every picture in the history was sent
        with every request (50 screenshots made each request tens of MB and thousands of
        tokens). Past MAX_LIVE_PICTURES the oldest are retired down to KEEP_PICTURES at
        once, so the request prefix (and a provider's prompt cache) stays the same between
        trims. The stored conversation keeps them all."""
        live = self._live_pictures(messages)
        cap = self._picture_cap
        if len(live) > cap:
            keep = min(KEEP_PICTURES, max(1, cap // 2))
            self._retired_pictures.update(dict.fromkeys(live[: len(live) - keep], OLDER_PICTURE))
        if not self._retired_pictures:
            return messages
        out: list[Message] = []
        for m in messages:
            gone = [i for i in m.images if str(i.get("path")) in self._retired_pictures]
            if not gone:
                out.append(m)
                continue
            notes = " ".join(
                image_note(i).replace(
                    "is no longer available", self._retired_pictures[str(i.get("path"))]
                )
                for i in gone
            )
            kept = [i for i in m.images if str(i.get("path")) not in self._retired_pictures]
            out.append(replace(m, images=kept, content=f"{m.content}\n{notes}".strip()))
        return out

    def _ease_effort(self, emit: Callable[[ev.Event], None]) -> None:
        """After a reply that spent the whole output limit on reasoning: ask for one step
        less effort until a reply comes through. Only when an effort is configured (the
        provider then accepts the field); a gateway that pins the effort ignores it."""
        effort = self._effort or self.config.reasoning_effort or ""
        family = self._effort_family()
        configured = configured_efforts(self.config.model_efforts, self.config.model)
        easier = None
        if configured is not None:
            if effort in configured:
                index = configured.index(effort)
                if index:
                    easier = configured[index - 1]
        elif family is None:
            easier = EASIER_EFFORT.get(effort)
        else:
            native = effort
            if native not in family.native_levels and native in UNIVERSAL_EFFORTS:
                native = family.mapping[native]
            if native in family.native_levels:
                index = family.native_levels.index(native)
                if index:
                    easier = family.native_levels[index - 1]
        if easier is not None:
            self._effort = easier
            emit(
                ev.Notice(
                    kind="effort",
                    text=f"reasoning effort {easier} until a reply fits",
                )
            )

    def _replay_view(self, messages: list[Message]) -> list[Message]:
        """Drop reasoning the provider should not see again (``replay_reasoning`` policy)."""
        mode = self.config.replay_reasoning
        if mode == "all":
            return list(messages)
        boundary = len(messages) if mode == "none" else 0
        if mode == "turn":
            for i in range(len(messages) - 1, -1, -1):
                m = messages[i]
                if m.role == "user" and not m.meta.get("kind"):
                    boundary = i
                    break
        return [
            replace(m, reasoning=None)
            if m.role == "assistant" and m.reasoning and i < boundary
            else m
            for i, m in enumerate(messages)
        ]

    # -- tools --------------------------------------------------------------------

    def _stopped(self, loop: str | None) -> tuple[str, str]:
        """The status and reason of a run ended after a step's calls."""
        return ("loop", loop) if loop else ("error", f"stopped by a hook: {self._hook_halt}")

    async def _run_calls(
        self, calls: list[ToolCall], ctx: ToolContext, emit: Callable[[ev.Event], None]
    ) -> str | None:
        """Execute one assistant message's calls; append results. Returns a stop reason or None."""
        asked = calls
        if self._shelved:
            from karox6.mcp.shelf import unwrap

            calls = [self._known(unwrap(call), call) for call in asked]
        results: list[Message | None] = [None] * len(calls)
        index = 0
        sem = asyncio.Semaphore(max(self.config.max_parallel, 1))

        async def one(i: int) -> None:
            async with sem:
                result = await self._run_one(calls[i], ctx, emit)
                # The history pairs a result with the call the model made (mcp_call).
                results[i] = result if asked[i] is calls[i] else replace(result, name=asked[i].name)

        try:
            while index < len(calls):
                tool = self._lookup(calls[index].name)
                if tool is not None and tool.read_only:
                    batch = [index]
                    while index + len(batch) < len(calls):
                        nxt = self._lookup(calls[index + len(batch)].name)
                        if nxt is None or not nxt.read_only:
                            break
                        batch.append(index + len(batch))
                    tasks = [asyncio.create_task(one(i)) for i in batch]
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
                    index += len(batch)
                else:
                    await one(index)
                    index += 1
        except BaseException:
            # Cancelled (or a bug) mid-batch: keep the results of the calls that finished,
            # so the history - and a resumed session - shows what was already done.
            for call, own, result in zip(asked, calls, results, strict=True):
                ran = self._ran.pop(id(own), None)
                if result is not None:
                    self._append(result)
                elif ran is not None:
                    self._append(Message("tool", ran, tool_call_id=call.id, name=call.name))
            raise

        stop: str | None = None
        if self.guard.observe_step([(call.name, call.arguments) for call in calls]):
            what = " + ".join(dict.fromkeys(call.name for call in calls))
            stop = f"the same {what} call was repeated {self.config.loop_hard_stop} times in a row"
        notes = self.jobs.drain_finished()
        last = results[-1]
        if notes and last is not None:
            results[-1] = replace(last, content=last.content + "\n\n" + "\n".join(notes))
        try:
            await self._add_rules(calls, results, ctx, emit)
        finally:  # stopped here, the calls have run all the same
            for result in results:
                assert result is not None
                self._append(result)
        for text in self.guard.take_reminders():
            self._notice("loop_guard", text, emit)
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
        shown = {path for m in self.messages for path in m.meta.get("rules", ())}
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
            nested_instructions, paths, self.workspace, self._git_root, shown
        )
        last = results[-1]
        if text and last is not None:
            results[-1] = replace(
                last, content=f"{last.content}\n\n{text}", meta={**last.meta, "rules": files}
            )
            root = self._git_root or self.workspace
            names = ", ".join(
                Path(f).relative_to(root).as_posix() if Path(f).is_relative_to(root) else f
                for f in files
            )
            emit(ev.Notice(kind="rules", text=f"instructions read: {names}"))

    def _lookup(self, name: str) -> Tool | None:
        tool = self._tool_map.get(name)
        if tool is not None:
            return tool
        norm = name.strip().lower().removeprefix("functions.")
        for key, value in self._tool_map.items():
            if key.lower() == norm:
                return value
        return None

    def _known(self, inner: ToolCall, asked: ToolCall) -> ToolCall:
        return inner if self._lookup(inner.name) is not None else asked

    async def _run_one(
        self, call: ToolCall, ctx: ToolContext, emit: Callable[[ev.Event], None]
    ) -> Message:
        emit(ev.ToolStarted(call_id=call.id, name=call.name, arguments=call.arguments))
        started = time.monotonic()
        tool = self._lookup(call.name)
        meta: dict[str, Any] = {}
        pictures: list[Path] = []
        if tool is None:
            names = ", ".join(self._tool_map)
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
                if tool.name in self._shelved:
                    schema = json.dumps(tool.parameters, ensure_ascii=False)
                    content += f" {tool.name} takes: {schema}"
                elif tool.name in self._brief:
                    from karox6.mcp.shelf import definition

                    content, is_error = definition(tool), False
            else:
                notes: list[str] = []
                if self._hook_halt:  # by an earlier call of this step
                    denied: str | None = f"Error: not run: a hook ended the run: {self._hook_halt}"
                else:
                    denied, args, notes = await self._pre_tool_hook(tool, args, emit)
                try:
                    if denied is not None:
                        result = ToolResult(denied, is_error=True, meta={"hook": "blocked"})
                    else:
                        if self._snapshotting is not None and not tool.read_only:
                            self._original = ctx.original = await self._snapshotting.result()
                            self._snapshotting = None
                        if self.before_change is not None and not tool.read_only:
                            await self.before_change()
                            self.before_change = None
                        result = await tool.run(args, ctx)
                        try:
                            result = await self._post_tool_hook(tool.name, args, result, emit)
                        except asyncio.CancelledError:  # stopped in the hook: the tool has run
                            self._ran[id(call)] = result.content[:GENERIC_TOOL_CAP]
                            raise
                    if notes:
                        result.content = _with_hook_notes(result.content, notes)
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
                        max_chars=GENERIC_TOOL_CAP,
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
            images=self._keep_pictures(pictures, meta),
        )

    # -- hooks (karox6.hooks) ---------------------------------------------------------

    def _hook_warnings(self, outcome: Any, emit: Callable[[ev.Event], None]) -> None:
        for text in outcome.warnings:
            emit(ev.Notice(kind="hook", text=text))  # for the user; the model is not told

    async def _prompt_hooks(
        self, prompt: str, emit: Callable[[ev.Event], None]
    ) -> tuple[str | None, str]:
        """SessionStart (first message of the chat) and UserPromptSubmit: (why the prompt
        is blocked or None, the prompt with the hooks' context)."""
        if not self._session_started:
            self._session_started = True
            if self.hooks.has("SessionStart"):
                source = "resume" if self.resumed else "startup"
                outcome = await self.hooks.run("SessionStart", {"source": source}, match=source)
                self._hook_warnings(outcome, emit)
                if outcome.halt:
                    self._session_started = False  # it is asked again with the next message
                    reason = outcome.reason or "(no reason given)"
                    emit(ev.Notice(kind="hook", text=f"a SessionStart hook blocked it: {reason}"))
                    return f"blocked by a hook: {reason}", prompt
                self._start_context = list(outcome.context)
        context = list(self._start_context)  # kept until a prompt gets through
        if self.hooks.has("UserPromptSubmit"):
            outcome = await self.hooks.run("UserPromptSubmit", {"prompt": prompt})
            self._hook_warnings(outcome, emit)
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

    async def _pre_tool_hook(
        self, tool: Tool, args: dict[str, Any], emit: Callable[[ev.Event], None]
    ) -> tuple[str | None, dict[str, Any], list[str]]:
        """(why the call is refused or None, the arguments to run it with, context notes)."""
        if not (self.hooks and self.hooks.has("PreToolUse")):
            return None, args, []
        outcome = await self.hooks.run("PreToolUse", {"tool_input": args}, tool=tool.name)
        self._hook_warnings(outcome, emit)
        if outcome.halt:
            self._hook_halt = outcome.reason or "(no reason given)"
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
            if not await self._make_approver(emit)(request):
                why = f"it needs the user's yes, which was not given ({outcome.ask})"
                return f"Error: a PreToolUse hook held this call: {why}", args, []
        return None, args, list(outcome.context)

    async def _post_tool_hook(
        self, name: str, args: dict[str, Any], result: ToolResult, emit: Callable[[ev.Event], None]
    ) -> ToolResult:
        if not (self.hooks and self.hooks.has("PostToolUse")):
            return result
        response = {"output": result.content[:20_000], "is_error": result.is_error}
        outcome = await self.hooks.run(
            "PostToolUse", {"tool_input": args, "tool_response": response}, tool=name
        )
        self._hook_warnings(outcome, emit)
        if outcome.halt:
            self._hook_halt = outcome.reason or "(no reason given)"
        notes = list(outcome.context)
        if outcome.block:
            notes.insert(0, "a PostToolUse hook objects: " + (outcome.reason or "(no reason)"))
        if notes:
            result.content = _with_hook_notes(result.content, notes)
        return result

    def _keep_pictures(self, pictures: list[Path], meta: dict[str, Any]) -> list[dict[str, str]]:
        """Copy a tool result's pictures into the session (later requests send the same
        bytes whatever happens to the originals); a screenshot arrives as PNG bytes."""
        shot = meta.pop("image_png", None)
        kind = "png"
        if shot is None and isinstance(meta.get("image_jpeg"), bytes | bytearray):
            shot, kind = meta.pop("image_jpeg"), "jpeg"
        if not pictures and not isinstance(shot, bytes | bytearray):
            return []
        folder = self.store.dir / "images"
        kept: list[dict[str, str]] = []
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if isinstance(shot, bytes | bytearray):
                suffix = ".jpg" if kind == "jpeg" else ".png"
                target = folder / f"tool-{uuid.uuid4().hex[:12]}{suffix}"
                target.write_bytes(bytes(shot))
                kept.append({"path": str(target), "media_type": f"image/{kind}"})
            for source in pictures[:MAX_TOOL_PICTURES]:
                suffix = source.suffix.lower()
                if suffix not in IMAGE_TYPES:
                    continue
                target = folder / f"tool-{uuid.uuid4().hex[:12]}{suffix}"
                shutil.copyfile(source, target)
                kept.append({"path": str(target), "media_type": IMAGE_TYPES[suffix]})
        except OSError:
            pass  # the text result still says what the picture was
        return kept

    def _make_approver(self, emit: Callable[[ev.Event], None]) -> Approver:
        async def approve(request: Any) -> bool:
            self._approvals += 1  # one count per run: the MCP bridge counts along
            request_id = f"approval-{self._approvals}"
            emit(
                ev.ApprovalRequested(
                    request_id=request_id,
                    tool=request.tool,
                    summary=request.summary,
                    rule=request.rule,
                    reason=request.reason,
                )
            )
            approved = await self.approver(request)
            emit(ev.ApprovalResolved(request_id=request_id, approved=approved, by="approver"))
            return approved

        return approve

    # -- context ------------------------------------------------------------------

    async def _spawn_subagent(self, prompt: str, label: str, ctx: ToolContext) -> ToolResult:
        """Run a child session on ``prompt``; return its final report as a tool result."""
        from karox6.tools.agent import SUBAGENT_APPEND
        from karox6.tools.fs import ReadTool
        from karox6.tools.search import GlobTool, GrepTool
        from karox6.tools.shell import ShellTool

        self._subagents += 1
        number = self._subagents
        cfg = self.config
        config = replace(
            cfg,
            subagents=False,
            memory=False,
            chat=False,
            progress_guard=False,
            snapshot_on_finish=False,
            stream_deltas=False,
            max_steps=min(cfg.max_steps or SUBAGENT_MAX_STEPS, SUBAGENT_MAX_STEPS),
            max_seconds=self._subagent_seconds(),
            max_cost_usd=cfg.max_cost_usd and max(cfg.max_cost_usd - self.cost_usd, 1e-9),
            system_append="\n\n".join(p for p in (cfg.system_append, SUBAGENT_APPEND) if p),
        )
        child = Session(
            config,
            self.provider,
            shell=self.shell,
            tools=[ShellTool(self.shell), ReadTool(), GrepTool(), GlobTool()],
            session_id=f"{self.session_id}.agent-{number}",
        )
        if self.hooks:
            child.hooks = self.hooks.for_tools(child.session_id)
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
            self.usage.add(child.usage)
            self.cost_usd += child.cost_usd
            with contextlib.suppress(Exception):
                self.store.append(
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
        self._last_input_tokens = self._last_cached_tokens = 0
        self._chars_since_measure = 0

    def note_for_model(self, kind: str, text: str) -> None:
        """Add a harness note to the conversation between turns (the model reads it with
        the next request; it is not a user turn)."""
        self._append(Message("user", text, meta={"kind": kind}))

    def rewind(self, count: int) -> list[Message]:
        """Drop the conversation after its first ``count`` messages (``/undo``); the
        dropped messages are returned so that a redo can put them back."""
        count = max(min(count, len(self.messages)), 0)
        dropped = self.messages[count:]
        if dropped:
            self.messages = self.messages[:count]
            self.store.reset(self.messages)
            self._last_input_tokens = self._last_cached_tokens = 0
            self._chars_since_measure = 0
        return dropped

    def extend(self, messages: list[Message]) -> None:
        """Put messages back at the end of the conversation (the redo of ``rewind``)."""
        if messages:
            self.messages = [*self.messages, *messages]
            self.store.reset(self.messages)
            self._last_input_tokens = self._last_cached_tokens = 0
            self._chars_since_measure = 0

    def _too_many_pictures(self, exc: ProviderError, emit: Callable[[ev.Event], None]) -> bool:
        """The provider takes at most N pictures per request: resend fewer (the model
        still sees; nothing is remembered as "no pictures")."""
        limit = image_limit(exc.code, str(exc.args[0]))
        if limit is None or limit < 1 or self._picture_cap <= max(1, limit // 2):
            return False
        self._picture_cap = max(1, limit // 2)
        emit(
            ev.Notice(
                kind="no_images",
                text=f"the provider takes at most {limit} pictures per request: only the "
                f"newest {self._picture_cap} are resent",
            )
        )
        return True

    def _picture_refused(self, exc: ProviderError, emit: Callable[[ev.Event], None]) -> bool:
        """The provider refused the request for a picture in it (broken, too many pixels) or
        for its size with the pictures: go on without those that were not in a request it
        answered, or without all but the newest. They would fail every later request too."""
        live = self._live_pictures(self.messages)
        if not live:
            return False
        if bad_picture(exc.code, str(exc.args[0])):
            gone = [path for path in live if path not in self._taken_pictures] or live
        elif exc.status == 413 and _bytes_of(live) > BIG_PICTURES:
            gone = live[:-1] or live
        else:
            return False
        self._retired_pictures.update(dict.fromkeys(gone, REFUSED_PICTURE))
        self._last_input_tokens = self._last_cached_tokens = 0
        names = ", ".join(sorted({Path(path).name for path in gone}))
        reason = str(exc.args[0]).strip()[:200]
        emit(ev.Notice(kind="no_images", text=f"left out {names}: {reason}"))
        return True

    def _images_refused(self, exc: ProviderError, emit: Callable[[ev.Event], None]) -> bool:
        """The provider said the model takes no pictures: remember it (for this model,
        in the KaroX home) and send without them. Once: a second refusal is an error."""
        if self.model().vision is False or not rejects_images(exc.code, str(exc.args[0])):
            return False
        if not any(m.images for m in self.messages):
            return False
        server = getattr(self.provider, "base_url", None)
        server = server if isinstance(server, str) else None
        remember(self.config.home, self.config.model, server, vision=False)
        self._model_facts = (
            self.config.model,
            replace(self.model(), vision=False, source="learned"),
        )
        emit(
            ev.Notice(
                kind="no_images",
                text=f"{self.config.model} does not take pictures: sent without them "
                "(remembered; models.json in the KaroX home changes it)",
            )
        )
        return True

    def _tool_refused(self, exc: ProviderError, emit: Callable[[ev.Event], None]) -> bool:
        """The provider refused the arguments' schema of an MCP tool. It would refuse every
        request with it, so that schema goes into the description instead: of the tools the
        error names, or of all when it names none (or did before)."""
        mcp = [t.name for t in self.tools if t.name.startswith("mcp__")]
        left = [name for name in mcp if name not in self._loose]
        said = str(exc.args[0])
        if exc.code != "bad_request" or not left or not _TOOL_REFUSED.search(said):
            return False
        numbers = [int(n) for n in _TOOL_NUMBER.findall(said)]
        named = {self.tools[n].name for n in numbers if n < len(self.tools)}
        named |= {name for name in left if re.search(rf"\b{re.escape(name)}\b", said)}
        chosen = [name for name in left if name in named] or left
        if self._loose:
            chosen = left
        self._loose.update(chosen)
        which = ", ".join(chosen[:5]) + (f" and {len(chosen) - 5} more" if chosen[5:] else "")
        emit(
            ev.Notice(
                kind="tool_schema",
                text=f"the provider refused the argument schema of {which} ({said[:200]}): "
                "sent as text",
            )
        )
        return True

    def reread_model_facts(self) -> None:
        """models.json changed (a provider's model list was read): look the model up again."""
        self._model_facts = None

    def forget_model_state(self, *, provider_changed: bool) -> None:
        """After /model or /setup: what the session learned about the old model (its
        smaller context window, the size of the last request) does not apply to the new
        one; after a provider switch, provider-native data in the history (thinking
        signatures, encrypted reasoning items, the reasoning field's name) is dropped,
        since another API rejects or misreads it. The conversation itself stays."""
        self._learned_window = None
        self._still_big = 0
        self._model_facts = None
        self._last_input_tokens = 0
        self._last_cached_tokens = 0
        self._effort = None
        if provider_changed:
            for message in self.messages:
                message.extra = {}
                for call in message.tool_calls:
                    call.extra = {}
            if self.messages:  # a resumed session must not bring it back
                self.store.reset(self.messages)

    def _subagent_seconds(self) -> float:
        """A subagent's time limit: its own cap, and never past the parent's deadline."""
        limit = float(min(self.config.max_seconds or SUBAGENT_MAX_SECONDS, SUBAGENT_MAX_SECONDS))
        if self._deadline is not None:
            limit = min(limit, max(self._deadline - time.monotonic(), 1.0))
        return limit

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
                self._append(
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

    def _append(self, message: Message) -> None:
        self.messages.append(message)
        self._chars_since_measure += (
            len(message.content)
            + len(message.reasoning or "")
            + sum(len(c.arguments) for c in message.tool_calls)
            + int(IMAGE_TOKENS * 3.5) * len(message.images)
        )
        self.store.message(message)

    def _notice(
        self,
        kind: str,
        text: str,
        emit: Callable[[ev.Event], None],
    ) -> None:
        self._append(Message("user", text, meta={"kind": kind}))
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
        cached = self._cache_active()
        if not cached:
            before = self._prune_for_compaction(before, record)
        pruned = bool(events)
        msg_tokens = estimate_tokens(self.messages)
        retain = min(int(self._threshold() * 0.2), max(msg_tokens // 4, 1))
        # An explicit compaction has its own time budget after the previous turn ended.
        previous_deadline = self._deadline
        self._deadline = (
            time.monotonic() + self.config.max_seconds
            if self.config.max_seconds is not None
            else None
        )
        try:
            summarized = await self._summarize(before, record, retain_tokens=retain, keep=keep)
            out_of_time = self._deadline is not None and time.monotonic() >= self._deadline
            if not summarized and cached:
                pruned = self._prune_for_compaction(before, record) < before
            if not summarized and not pruned and not out_of_time:
                await self._drop_head(before, record, retain_tokens=retain)
        finally:
            self._deadline = previous_deadline
        return events

    def context_tokens(self) -> int:
        if self._last_input_tokens:
            return self._last_input_tokens + int(self._chars_since_measure / 3.5)
        return estimate_tokens(self.messages, self.system_prompt)

    def _cache_active(self) -> bool:
        """The provider served most of the last request from its prompt cache."""
        return bool(self._last_input_tokens) and (
            self._last_cached_tokens * 2 >= self._last_input_tokens
        )

    async def _maybe_compact(self, emit: Callable[[ev.Event], None]) -> None:
        threshold = self._threshold()
        before = self.context_tokens()
        if before < max(threshold, self._still_big * 1.2):
            return
        self._still_big = 0
        await self._compact(before, threshold, emit)
        after = self.context_tokens()
        if after >= threshold:
            # What must stay (a very long task message) is over the threshold by itself:
            # the next checkpoint waits until there is something new to shorten.
            self._still_big = after

    async def _compact(self, before: int, threshold: int, emit: Callable[[ev.Event], None]) -> None:
        # Cutting the middle out of old tool results costs no model call, but it rewrites
        # early messages, so a provider with a prompt cache reads the whole conversation
        # again at the full price (measured: 0-6k of 250-300k tokens cached on the call
        # after a prune) and, in 11 of 16 recorded runs, the summary followed a few steps
        # later anyway. With a live cache the checkpoint comes first: its request reuses
        # the cached conversation, and the context restarts small. Without one (local
        # models) pruning stays the free first step.
        cached = self._cache_active()
        if not cached:
            before = self._prune_for_compaction(before, emit)
            if before < threshold:
                return
        try:
            summarized = await self._summarize(before, emit)
        except ProviderError as exc:
            # Even the summary request is too big for the model: shrink without it.
            if exc.code != "context_window":
                raise
            await self._recover_overflow(emit)
            return
        out_of_time = self._deadline is not None and time.monotonic() >= self._deadline
        if not summarized and cached and not out_of_time:
            before = self._prune_for_compaction(before, emit)
            if before < threshold:
                return
        if not summarized and not out_of_time:
            # No usable checkpoint (e.g. the model spent its output on reasoning twice):
            # shrink without the model, or every next step would pay for two more tries.
            await self._drop_head(before, emit)

    def _shrink_for_server(self, exc: ProviderError, emit: Callable[[ev.Event], None]) -> bool:
        """A server error that came back on every retry while the server is not down (a
        plain 5xx, not "unavailable", which is waited out): it fails on this request, and
        the same request cannot do better. In devt2b one request got HTTP 500 thirty times
        in 150 s while every other request on the key went through, and the run ended
        after two steps. Cut the middle out of every big tool result, the newest included
        (their spill files keep the whole text), so the caller can ask once more with a
        different, smaller request. False when there is nothing to cut."""
        if exc.code != "server" or exc.status in UNAVAILABLE_STATUSES:
            return False
        before = self.context_tokens()
        return self._prune_for_compaction(before, emit, keep_last=0) < before

    def _prune_for_compaction(
        self, before: int, emit: Callable[[ev.Event], None], *, keep_last: int = 6
    ) -> int:
        """Cut old tool results; the tokens then used (``before`` when nothing was cut)."""
        removed = prune_tool_results(self.messages, keep_last)
        if not removed:
            return before
        after = max(before - int(removed / 3.5), 0)
        self._last_input_tokens, self._chars_since_measure = after, 0
        self.store.reset(self.messages)
        emit(ev.Compacted(mode="prune", tokens_before=before, tokens_after=after))
        return after

    def model(self) -> ModelInfo:
        """What is known about the configured model (re-read after /model)."""
        name = self.config.model
        if self._model_facts is None or self._model_facts[0] != name:
            server = getattr(self.provider, "base_url", None)
            server = server if isinstance(server, str) else None
            self._model_facts = (name, model_info(name, self.config.home, server))
        return self._model_facts[1]

    def window_hint(self) -> int | None:
        """The window this session must stay under besides the configured one: what a
        context-window error taught it, or the model's known window."""
        known = [w for w in (self._learned_window, self.model().context_window) if w]
        return min(known) if known else None

    def _threshold(self) -> int:
        limit = self.config.compaction_threshold(self.window_hint())
        step = self.model().price_step
        if step and self.config.compact_at_tokens is None:
            # Room for what one turn adds (at most 11k tokens in the recorded long sessions).
            limit = min(limit, int(step * 0.9))
        return limit

    async def _recover_overflow(self, emit: Callable[[ev.Event], None]) -> bool:
        """After a context-window error: learn the smaller window, prune every big tool
        result, then summarize; if no summary can be made, keep the task, a checkpoint of
        the changed files and the recent tail. True when the conversation got smaller."""
        before = estimate_tokens(self.messages, self.system_prompt)
        sent = max(self.context_tokens(), before)
        # The provider refused about ``sent`` tokens: for this session stay well below
        # that (the configured window is left as it is).
        learned = max(int(sent * 0.85), 2_000)
        if self._learned_window is None or learned < self._learned_window:
            self._learned_window = learned
        pruned = self._prune_for_compaction(before, emit, keep_last=0) < before
        summarized = False
        try:
            # The head itself must fit in one request: summarize at most half of it.
            summarized = await self._summarize(
                estimate_tokens(self.messages, self.system_prompt),
                emit,
                head_budget=min(self.config.effective_window(self.window_hint()), sent) // 2,
            )
        except ProviderError as exc:
            if exc.code != "context_window":
                raise
        dropped = False if summarized else await self._drop_head(before, emit)
        after = estimate_tokens(self.messages, self.system_prompt)
        self._last_input_tokens, self._chars_since_measure = after, 0
        # Retry when anything was cut; the retry itself shows whether it now fits.
        return pruned or summarized or dropped

    async def _drop_head(
        self, before: int, emit: Callable[[ev.Event], None], *, retain_tokens: int | None = None
    ) -> bool:
        """Model-free fallback: keep the task message, a checkpoint and the recent tail."""
        retain = int(self._threshold() * 0.2) if retain_tokens is None else retain_tokens
        first_user = next((m for m in self.messages if m.role == "user"), None)
        head, tail = split_for_summary(self.messages, retain)
        if len(_user_turns(head)) == len(head):
            return False  # the user's own messages are kept as they are: nothing would go
        files = await asyncio.to_thread(self.files.changed_files)
        note = (
            "(No summary: the earlier part of the conversation no longer fit in the model's "
            "context window and was dropped. Re-read any file you need.)"
        )
        rebuilt = [m for m in _user_turns(head) if m not in tail]
        if first_user is not None and first_user not in tail and first_user not in rebuilt:
            rebuilt.insert(0, first_user)
        self.messages = [*rebuilt, checkpoint_message(note, files), *tail]
        self.store.reset(self.messages)
        after = estimate_tokens(self.messages, self.system_prompt)
        self._last_input_tokens, self._chars_since_measure = after, 0
        emit(ev.Compacted(mode="drop", tokens_before=before, tokens_after=after))
        return True

    async def _summary_call(
        self, request: ModelRequest, emit: Callable[[ev.Event], None]
    ) -> str | None:
        """The checkpoint text ("" when the model gave none); None when out of time."""
        timing = _CallTiming()

        def on_retry(_attempt: int, delay: float, exc: ProviderError) -> None:
            timing.retry(delay)
            self._account_failed(0, exc, emit)

        call = complete_with_retry(
            self.provider,
            request,
            lambda _delta: timing.delta(),
            self.config.retry,
            on_retry=on_retry,
        )
        # The run's time limit bounds compaction too (its retries included); on timeout
        # the history stays as it is and the main loop reports the limit.
        remaining = None
        if self._deadline is not None:
            remaining = max(self._deadline - time.monotonic(), 1.0)
        try:
            response = await asyncio.wait_for(call, remaining)
        except TimeoutError:
            return None
        except ProviderError as exc:
            self._account_failed(0, exc, emit)
            if exc.code != "empty_response":
                raise
            return ""  # no checkpoint, but no reason to end the run: the caller goes on without
        self._account(0, response, emit, measures_context=False, timing=timing)
        if response.message.tool_calls or response.finish_reason in ("length", "content_filter"):
            # A preamble before a tool call ("let me check the file") or a summary cut at
            # the token limit is not a checkpoint; replacing the history with it would
            # lose the work it was meant to keep.
            return ""
        return response.message.content.strip()

    async def _summarize(
        self,
        before: int,
        emit: Callable[[ev.Event], None],
        head_budget: int | None = None,
        retain_tokens: int | None = None,
        keep: str = "",
    ) -> bool:
        """Replace the older history with a model-written checkpoint; True on success."""
        began = time.monotonic()
        retain = int(self._threshold() * 0.2) if retain_tokens is None else retain_tokens
        first_user = next((m for m in self.messages if m.role == "user"), None)
        head, tail = split_for_summary(self.messages, retain)
        if len(_user_turns(head)) == len(head):
            return False  # the user's own messages are kept as they are: nothing would go
        # The user's own messages in the head are kept verbatim beside the checkpoint: a
        # later requirement ("keep the public API") must not depend on the summary.
        cut = [m for m in _user_turns(head) if m is not first_user]
        if head_budget is not None:
            # Keep the newest part of the head that fits; older tool work is lost, but the
            # user's own messages are kept as they are and the checkpoint lists the changed
            # files.
            while len(head) > 1 and estimate_tokens(head, self.system_prompt) > head_budget:
                head = head[max(len(head) // 4, 1) :]
                while head and head[0].role == "tool":
                    head = head[1:]
            if not head:
                return False
            if head[0].role != "user":  # Claude and Gemini take no conversation begun by a reply
                left_out = "[The beginning of the conversation was left out: it did not fit.]"
                head = [Message("user", left_out, meta={"kind": "left_out"}), *head]
        request = self._request()
        # The instruction is marked as a harness message, not a new user turn: reasoning
        # is then replayed exactly as in the step before, so the request is the cached
        # conversation plus one message (as a "turn" it dropped all reasoning, the prefix
        # changed and the whole head was billed at the full price).
        wanted = COMPACTION_INSTRUCTION
        if keep.strip():
            wanted += (
                "\n\nThe user asks that the checkpoint keeps this in full detail, whatever else is "
                f"shortened: {keep.strip()}"
            )
        ask = Message("user", wanted, meta={"kind": "compaction_request"})
        # Tool schemas stay in the first try so the cached prefix is reused; a model that
        # answers with a tool call instead of text gets one retry without tools.
        for recovery in range(MAX_RECOVERIES + 1):
            request.messages = self._wire([*head, ask])  # the same pictures rule as every step
            try:
                summary = await self._summary_call(request, emit)
                break
            except ProviderError as exc:
                if recovery == MAX_RECOVERIES or not (
                    self._too_many_pictures(exc, emit)
                    or self._picture_refused(exc, emit)
                    or self._images_refused(exc, emit)
                ):
                    raise
        if summary is None:
            return False
        if not summary:
            most = self.config.max_cost_usd
            if most is not None and self.config.price and self.cost_usd >= most:
                return False  # the first try used up the budget
            summary = await self._summary_call(replace(request, tools=[]), emit)
            if not summary:
                return False
        files = await asyncio.to_thread(self.files.changed_files)
        rebuilt: list[Message] = []
        if first_user is not None and first_user not in tail:
            rebuilt.append(first_user)
        rebuilt.extend(cut)
        rebuilt.append(checkpoint_message(summary, files))
        rebuilt.extend(tail)
        self.messages = rebuilt
        self.store.reset(self.messages)
        after = estimate_tokens(self.messages, self.system_prompt)
        self._last_input_tokens, self._chars_since_measure = after, 0
        emit(
            ev.Compacted(
                mode="summary",
                tokens_before=before,
                tokens_after=after,
                duration_s=round(time.monotonic() - began, 2),
            )
        )
        return True


@dataclass
class _Turn:
    """One user turn under way: what its steps count and how it ends."""

    ctx: ToolContext
    emit: Callable[[ev.Event], None]
    started: float
    start_usage: dict[str, int]
    start_cost: float
    start_files: dict[str, tuple[int, int] | None] = field(default_factory=dict)
    monitor: WorkspaceMonitor | None = None
    guard: ProgressGuard | None = None
    steps: int = 0
    truncations: int = 0
    empties: int = 0  # empty replies answered with EMPTY_REPLY_NOTICE
    shrinks: int = 0  # requests made smaller after a server error that kept coming back
    stop_blocks: int = 0  # times a Stop hook sent the model back to work
    status: str = "completed"
    reason: str = ""
    final_text: str = ""

    def end(self, status: str, reason: str) -> bool:
        self.status, self.reason = status, reason
        return False

    def may_ask_again(self, exc: ProviderError) -> bool:
        return exc.code == "empty_response" and self.empties < MAX_EMPTY_REPLIES


class _CallTiming:
    """Timing of one model call across its retries (monotonic clock)."""

    __slots__ = ("attempt_start", "first_delta", "retries", "start")

    def __init__(self) -> None:
        self.start = self.attempt_start = time.monotonic()
        self.first_delta: float | None = None
        self.retries = 0

    def delta(self) -> None:
        if self.first_delta is None:
            self.first_delta = time.monotonic()

    def retry(self, delay: float) -> None:
        # The next attempt starts after the wait; deltas of the failed one do not count.
        self.retries += 1
        self.attempt_start = time.monotonic() + delay
        self.first_delta = None

    def done(self) -> dict[str, Any]:
        end = time.monotonic()
        return {
            "latency_s": round(end - self.attempt_start, 2),
            "ttft_s": (
                round(self.first_delta - self.attempt_start, 2)
                if self.first_delta is not None
                else None
            ),
            "total_s": round(end - self.start, 2),
            "retries": self.retries,
        }


def _user_turns(messages: list[Message]) -> list[Message]:
    """The user's own messages (not harness notices or checkpoints)."""
    return [m for m in messages if m.role == "user" and not m.meta.get("kind")]


def _inside(path: Path, workspace: Path) -> tuple[str, ...]:
    """``path`` relative to the workspace when it lies inside it (else nothing)."""
    try:
        return (path.resolve().relative_to(workspace).as_posix(),)
    except ValueError:
        return ()


_PAGE_TOOLS = ("browser", "page_screenshot")
# Long to describe and rarely used: told in a sentence, in full when called without arguments.
BRIEF = {
    "desktop": "Use apps on the user's Windows desktop: read a window, click, type.",
    "browser": "Use a real web browser: open a page, read it, click, type, run checks in it.",
    "page_screenshot": "Look at a web page: a screenshot and the errors of its console.",
}
HOW = " Call it without arguments first: the answer says how it is used."


def _has_pages(workspace: Path) -> bool:
    """A folder where web pages are likely the work: an empty one, or with a page on top."""
    try:
        names = [p.name for p in workspace.iterdir() if not p.name.startswith(".")]
    except OSError:
        return True
    return not names or any(n == "package.json" or n.endswith((".html", ".htm")) for n in names)


def _command_text(arguments: str) -> str:
    """A shell call's command (with its workdir); empty when the arguments are invalid."""
    try:
        data = json.loads(arguments or "{}")
    except (ValueError, TypeError):
        return ""
    if not isinstance(data, dict) or not isinstance(data.get("command"), str):
        return ""
    command: str = data["command"]
    workdir = data.get("workdir")
    return f"cd {workdir}; {command}" if isinstance(workdir, str) and workdir else command


def _without_images(messages: list[Message]) -> list[Message]:
    """Copies of ``messages`` with each picture replaced by a line of text: for a model
    that takes none (the stored conversation keeps them)."""
    out: list[Message] = []
    for m in messages:
        if not m.images:
            out.append(m)
            continue
        notes = " ".join(
            image_note(image).replace(
                "is no longer available", "not shown: this model takes no pictures"
            )
            for image in m.images
        )
        out.append(replace(m, images=[], content=f"{m.content}\n{notes}".strip()))
    return out


MAX_TOOL_PICTURES = 4  # per tool result
OLDER_PICTURE = "not resent (older picture; take a new one)"
REFUSED_PICTURE = (
    "not sent: the provider refused it (broken, or too large in pixels or bytes; "
    "scale it down or convert it to see it)"
)
BIG_PICTURES = 3_000_000  # bytes of pictures that can be why a request is too large


def _bytes_of(paths: list[str]) -> int:
    total = 0
    for path in paths:
        with contextlib.suppress(OSError):
            total += Path(path).stat().st_size
    return total


MAX_LIVE_PICTURES = 8  # pictures resent with each request before the oldest are retired
KEEP_PICTURES = 4  # how many stay after a trim


def _tool_pictures(messages: list[Message]) -> list[Message]:
    """Tool messages carry text only on the wire (most APIs take no pictures there): the
    pictures of a run of results follow it as one user message."""
    if not any(m.role == "tool" and m.images for m in messages):
        return messages
    out: list[Message] = []
    waiting: list[tuple[str, dict[str, str]]] = []

    def flush() -> None:
        if waiting:
            names = ", ".join(dict.fromkeys(name for name, _ in waiting))
            text = f"[pictures from the tool results above: {names}]"
            out.append(
                Message(
                    "user", text, images=[i for _, i in waiting], meta={"kind": "tool_pictures"}
                )
            )
            waiting.clear()

    for m in messages:
        if m.role == "tool" and m.images:
            out.append(replace(m, images=[]))
            waiting.extend((m.name or "tool", image) for image in m.images)
            continue
        if m.role != "tool":
            flush()
        out.append(m)
    flush()
    return out


def _with_hook_notes(content: str, notes: list[str]) -> str:
    return f"{content}\n[hook] " + "\n[hook] ".join(notes)
