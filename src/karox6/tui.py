"""The chat: one conversation at a prompt, inline or behind the full screen.

Inline it streams into the terminal's normal scrollback. Line editing and history come from
prompt_toolkit; if that cannot be imported, from plain ``input()``. All input and output goes
through injected callables, so the chat is tested without a terminal.
"""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from karox6 import update_process
from karox6.chat_ahead import ReadAhead
from karox6.chat_bridge import ChatBridge
from karox6.chat_checks import REPAIR, LaterChecks
from karox6.chat_commands import APPROVAL_MODES
from karox6.chat_dispatch import Commands
from karox6.chat_effort import EffortChoice
from karox6.chat_features import McpState
from karox6.chat_fint import Fint
from karox6.chat_images import ImageQueue
from karox6.chat_input import PromptInterrupt, ReadLine
from karox6.chat_jobs import NoModelYet
from karox6.chat_mcp import McpCommand
from karox6.chat_mentions import MENTION_RE, expand_file_mentions, format_bytes
from karox6.chat_models import ModelChoice
from karox6.chat_questions import Questions
from karox6.chat_render import Renderer
from karox6.chat_reports import Reports
from karox6.chat_sessions import Sessions
from karox6.chat_skills import SkillList
from karox6.chat_status import Status
from karox6.chat_undo import TurnHistory
from karox6.chat_updates import Updates
from karox6.chat_work import DisplayFactory, TurnView, Work, Write
from karox6.core import events as ev
from karox6.tui_text import Palette, glyph_set, plain_text

if TYPE_CHECKING:
    from karox6.core.config import SessionConfig
    from karox6.core.session import Session
    from karox6.tools.base import Tool
    from karox6.tui_theme import Theme


JOB_GRACE_S = 1.5  # a quit waits this long for background work (an update, the bridge)


def _default_copy_text(text: str) -> str:
    """How ``/copy`` copies when no clipboard writer was injected: the system
    clipboard; OSC 52 is sent to stdout only when it is a terminal."""
    from karox6.clipboard import copy_text

    def emit(seq: str) -> None:
        sys.stdout.write(seq)
        sys.stdout.flush()

    return copy_text(text, emit_osc52=emit if sys.stdout.isatty() else None)


class ChatApp:
    def __init__(
        self,
        *,
        config: SessionConfig,
        provider: Any,
        read_line: ReadLine,
        write: Write,
        read_answer: ReadLine | None = None,
        approval_mode: str = "ask",
        color: bool = False,
        encoding: str | None = "utf-8",
        extra_tools: list[Tool] | None = None,
        session_kwargs: dict[str, Any] | None = None,
        bridge_agent_args: list[str] | None = None,
        bridge_env: dict[str, str] | None = None,
        read_secret: ReadLine | None = None,
        initialize: Callable[[ChatApp], Awaitable[dict[str, Any]]] | None = None,
        before_turn: Callable[[ChatApp], Awaitable[None]] | None = None,
        display_factory: DisplayFactory | None = None,
        columns: Callable[[], int] | None = None,
        snapshots: bool = False,
        prefill: Callable[[str], None] | None = None,
        theme: Theme | None = None,
        legacy_glyphs: bool = False,
        write_block: Callable[[str, str], None] | None = None,
        live: Callable[[str], None] | None = None,
        copy_to_clipboard: Callable[[str], str] | None = None,
        effort_base_url: str | None = None,
    ) -> None:
        if approval_mode not in APPROVAL_MODES:
            raise ValueError(f"approval mode must be one of {APPROVAL_MODES}")
        self.config = config
        self.provider = provider
        self.read_line = read_line
        self._read_answer = read_answer or read_line
        self.write = write
        self.approval_mode = approval_mode
        self.paint = Palette(color, theme)
        self.glyph = glyph_set(encoding, legacy_glyphs)
        self._copy_text = copy_to_clipboard or _default_copy_text
        self.effort_base_url = effort_base_url
        self._last_turn_s: float | None = None  # how long the last turn took
        self.extra_tools = list(extra_tools or [])
        self.show_reasoning = False
        self._initialize = initialize
        self._before_turn = before_turn
        self._session_task: asyncio.Task[Session] | None = None
        self._opening = asyncio.Lock()
        self.ahead = ReadAhead(self)
        self._display_factory = display_factory
        self._columns = columns  # terminal width in cells, for text that must not wrap
        self.view = Renderer(self, live, write_block)
        self.work = Work(self)
        self.status = Status(self)
        self.mcp: McpState | None = None  # set when the MCP servers were connected
        self.snapshots = snapshots  # record the workspace around each turn (for /undo)
        self._prefill = prefill  # puts text into the input line (an undone message)
        self._fork_source: dict[str, Any] | None = None  # --fork: history to start from
        self.replay_on_start = False  # --resume: show the saved conversation at the start
        self.key_name = ""  # the saved key of this provider (credentials-<name>)
        # The full-screen list picker (title, items, current) -> choice or None; without
        # it /model and /provider print numbered lists.
        self.picker: Callable[..., Awaitable[str | None]] | None = None
        self.models = ModelChoice(self)
        self.history = TurnHistory(self)
        self.images = ImageQueue(self)
        self._read_secret = read_secret or self._read_answer
        self.questions = Questions(self)
        self.updates = Updates(self)
        self.mcp_command = McpCommand(self)
        self.effort = EffortChoice(self)
        self.skills = SkillList(self)
        self.reports = Reports(self)
        self.checks = LaterChecks(self)
        self.fint = Fint(self)
        self.session: Session
        if initialize is None:
            self.session = self._new_session(**(session_kwargs or {}))
        self.bridge = ChatBridge(self)
        self.bridge_agent_args = list(bridge_agent_args or [])
        self.bridge_env = dict(bridge_env or {})
        # Set while the chat has no model yet: takes the first /setup choice (the caller
        # fills in what the lazy start builds the provider from).
        self.adopt_model: Callable[[Any], None] | None = None
        self.sessions = Sessions(self)
        self.commands = Commands(self)

    # -- lifecycle ------------------------------------------------------------------

    async def _ensure_session(self) -> None:
        if self.adopt_model is not None:
            raise NoModelYet
        async with self._opening:  # the first message may come while the session opens
            await self._open_session()

    async def _open_session(self) -> None:
        if self._initialize is not None:
            if self._session_task is None:
                kwargs = await self._initialize(self)
                self._session_task = asyncio.create_task(
                    asyncio.to_thread(self._new_session, **kwargs)
                )
            try:
                self.session = await asyncio.shield(self._session_task)
            except Exception:
                self._session_task = None
                raise
            self._session_task = None
            self._initialize = None
            if self._fork_source is not None:
                source, self._fork_source = self._fork_source, None
                self.session.take_history(
                    source["messages"], source["usage"], source["cost_usd"], source["session_id"]
                )
                self.write(
                    f"forked from {source['session_id']}: {len(self.session.messages)} messages, "
                    f"now in {self.session.session_id}\n"
                )

    def _new_session(self, **kwargs: Any) -> Session:
        from karox6.core.session import Session

        fresh = Session(
            self.config,
            self.provider,
            approver=self.questions.approve,
            extra_tools=self.extra_tools,
            **kwargs,
        )
        before = getattr(self, "session", None)
        if before is not None:  # /new, /resume, /fork: a server started before goes on
            fresh.jobs = before.jobs
            if before.later is not None:
                self.checks.stop(before.later)
        self.fint.attach(fresh)
        return fresh

    async def run(self, *, banner: bool = True) -> int:
        """The chat loop. ``banner=False``: the caller has already shown the welcome card
        (the full-screen app puts it into its very first frame)."""
        if banner:
            self.write(self.status.banner())
        if self.replay_on_start and self.adopt_model is None:  # else: after /setup
            await self.sessions.open_resumed()
        if self.snapshots:
            # The first snapshot reads the whole project: start it while the user types.
            # Held here: a task that nothing refers to may be collected before it ends.
            self._warmup = asyncio.ensure_future(self.history.snapshot())
        if self.adopt_model is None:
            self.ahead.start()
        exit_armed = False
        while True:
            try:
                text = (await self.read_line(self.glyph["prompt"])).strip()
            except EOFError:
                break
            except KeyboardInterrupt as exc:
                empty = not isinstance(exc, PromptInterrupt) or exc.empty
                if empty and exit_armed:
                    break
                exit_armed = empty
                if empty:
                    self.write("Press Ctrl+C again to exit.\n")
                continue
            exit_armed = False
            if self.images.next is not None and (not text or text.startswith("/")):
                # A command takes no pictures: they go with the next message.
                self.images.carry()
            if not text:
                continue
            try:
                if text.startswith("/"):
                    if await self.commands.run(text) == "quit":
                        break
                    continue
                exit_armed = await self.turn(text) == "cancelled"
            except NoModelYet:
                self.commands.no_model_hint()
        await self.close()
        self.write("\n")
        return 0

    async def close(self) -> None:
        """Stop what the chat started beside it (the bridge and its Tailscale route)."""
        await self.ahead.close()
        await self.fint.close()
        if self.updates.running:
            update_process.abort()  # kill the update's clone/pip instead of hanging on its timeouts
        if self.work.tasks:
            # A moment to finish and say how it ended (an aborted update fails at once),
            # then whatever still runs is dropped.
            await asyncio.wait(list(self.work.tasks), timeout=JOB_GRACE_S)
        for task in list(self.work.tasks):
            task.cancel()
        for task in list(self.work.tasks):
            with contextlib.suppress(BaseException):
                await task
        if self._session_task is not None:
            with contextlib.suppress(Exception):
                await self._session_task
            self._session_task = None
        await self.bridge.close(JOB_GRACE_S)
        session = getattr(self, "session", None)  # none yet when the chat ends early
        if session is not None:  # the servers its turns started
            with contextlib.suppress(Exception):
                await session.close()
        self.history.abort()

    # -- turns ----------------------------------------------------------------------

    async def turn(self, text: str, *, label: str | None = None) -> str:
        """Run one user turn with interruptible terminal output. ``label`` is what the
        turn is called in /undo when ``text`` is a built-in prompt (``/init``)."""
        if self.adopt_model is not None:
            raise NoModelYet  # before the progress display starts
        phase = "Preparing session" if self._initialize is not None else "Model thinking"
        status = await self.work.run_turn(lambda: self._consume(text, label), phase)
        if status == "completed":
            self.ahead.start()
        return status

    # -- background work ------------------------------------------------------------

    async def _consume(self, text: str, label: str | None = None) -> str:
        self.ahead.stop()
        await self._ensure_session()
        if self._before_turn is not None:
            await self._before_turn(self)
            self._before_turn = None
        if (sent := await self.checks.before_turn(text)) is None:
            return "completed"
        if text == REPAIR:
            label = text
        text, prompt = sent, label or text
        images: list[dict[str, str]] = []
        if label is None:
            text, images = self.images.attach(text)
        if label is None and MENTION_RE.search(text):
            mention = await asyncio.to_thread(expand_file_mentions, text, self.session.workspace)
            for warning in mention.warnings:
                self.write(self.paint("yellow", f"  {plain_text(warning)}") + "\n")
            items = []
            for rel, path, size, truncated in mention.attached:
                if not truncated:
                    self.session.files.observe(path)
                size_label = f"{format_bytes(size)}{', truncated' if truncated else ''}"
                items.append(f"{plain_text(rel)} ({size_label})")
            if items:
                self.write(self.paint("dim", "  attached: " + ", ".join(items)) + "\n")
            text = mention.text
        self.work.phase = "Model thinking"
        status = "error"
        count = 0
        record = await self.history.begin(prompt)
        recorded = False
        try:
            async with contextlib.aclosing(self.session.run(text, images)) as events:
                async for event in events:
                    if isinstance(event, ev.RunFinished):
                        status = event.status
                        # Before the closing line is printed: "[completed]" on screen
                        # means the turn is over, so a Ctrl+C after it is for the prompt.
                        self.work.phase = "Finishing"
                        recorded = True
                        await self.history.finish_and_wait(record)
                        if status == "cancelled":
                            continue  # the turn prints its stop marker after cleanup
                    self.view.show(event)
                    count += 1
                    if count % 32 == 0:
                        await asyncio.sleep(0)
        finally:
            if not recorded:  # stopped or failed part-way: recorded in the background
                self.history.finish(record)
        return status


# -- terminal wiring ------------------------------------------------------------------


def terminal_display(
    write: Write, status: Callable[[], str], interrupt: Callable[[], None]
) -> TurnView | None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    try:
        from karox6.tui_terminal import TurnDisplay
    except ImportError:
        return None
    return TurnDisplay(write, status, interrupt)
