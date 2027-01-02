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
from collections.abc import AsyncGenerator, Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from karox6 import __version__
from karox6.context.compaction import estimate_tokens
from karox6.core import events as ev
from karox6.core.compactor import Compactor
from karox6.core.config import SessionConfig
from karox6.core.hook_gate import HookGate
from karox6.core.loop import Loop
from karox6.core.loopguard import LoopGuard
from karox6.core.messages import IMAGE_TOKENS, Message, Usage
from karox6.core.pictures import Pictures
from karox6.core.prompt import (
    BASE_PROMPT,
    FINAL_CHECK_PROMPT,
    build_system_prompt,
    find_git_root,
    with_chat,
    without_moment,
)
from karox6.core.requests import Requests
from karox6.core.review import Review
from karox6.core.store import CANCELLED_RESULT, SessionStore, new_session_id
from karox6.core.subagent import Subagents
from karox6.core.tool_calls import ToolCalls
from karox6.core.turn_end import TurnEnd
from karox6.models import ModelInfo, model_info
from karox6.providers.base import Provider
from karox6.tools.base import Approver, Tool, deny_all
from karox6.tools.baseline import Baseline, Snapshotting
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.registry import build_tools
from karox6.tools.shell import ShellInfo, detect_shell

if TYPE_CHECKING:
    from karox6.tools.finalcheck.later import Later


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
        self.review = Review(self)  # of the change by a second model (fint)
        self.subagents = Subagents(self)
        self.tools = [
            *(
                tools
                if tools is not None
                else build_tools(self.shell, apply_patch=config.apply_patch, home=config.home)
            ),
            *(extra_tools or []),
        ]
        self.skills: list[Any] = []
        self.git_root = find_git_root(self.workspace)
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
        self.later: Later | None = None  # set by a chat: a long final_check goes on beside it
        self.snapshotting: Snapshotting | None = None  # while it is being recorded
        self.loop = Loop(self)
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
        self.ending = TurnEnd(self)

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
                await self.loop.drive(prompt, emit, images or [])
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

    async def close(self) -> None:
        """Stop what the tools started: background jobs, the browser."""
        await self.jobs.shutdown()
        for tool in self.tools:
            if close := getattr(tool, "close", None):
                with contextlib.suppress(Exception):
                    await close()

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
        self.context.forget_size()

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
            self.context.forget_size()
        return dropped

    def extend(self, messages: list[Message]) -> None:
        """Put messages back at the end of the conversation (the redo of ``rewind``)."""
        if messages:
            self.messages = [*self.messages, *messages]
            self.store.reset(self.messages)
            self.context.forget_size()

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
        if getattr(self.provider, "window", None):  # of a local server, for the old model
            self.provider.window = None  # type: ignore[attr-defined]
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

    def notice(self, kind: str, text: str, emit: Callable[[ev.Event], None]) -> None:
        self.append(Message("user", text, meta={"kind": kind}))
        emit(ev.Notice(kind=kind, text=text))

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
        context-window error taught it, what a local server gives the model, or the model's
        known window."""
        served = getattr(self.provider, "window", None)
        served = served if isinstance(served, int) else None
        known = [w for w in (self.context.learned_window, served, self.model().context_window) if w]
        return min(known) if known else None

    def result_chars(self, most: int) -> int:
        """How much of one tool's result the model gets: a fifth of a small window."""
        return min(most, int(self.config.effective_window(self.window_hint()) * 0.7))


def _inside(path: Path, workspace: Path) -> tuple[str, ...]:
    """``path`` relative to the workspace when it lies inside it (else nothing)."""
    try:
        return (path.resolve().relative_to(workspace).as_posix(),)
    except ValueError:
        return ()
