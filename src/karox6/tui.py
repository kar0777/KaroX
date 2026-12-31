"""Interactive terminal UI: an inline chat on the shared core (M3).

The chat streams into the terminal's normal scrollback (no full-screen takeover), so
output stays searchable and copyable after the session ends. Line editing and history
come from prompt_toolkit (a dependency); if it cannot be imported the chat falls
back to plain ``input()``. All I/O goes through two injected callables, so the app is
tested without a terminal.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from karox6 import __version__
from karox6.chat_bridge import ChatBridge
from karox6.chat_commands import (
    APPROVAL_MODES,
    COMMAND_ALIASES,
    COMMANDS,
    LIVE_COMMANDS,
    SESSION_COMMANDS,
    format_help,
)
from karox6.chat_diff import show_diff
from karox6.chat_effort import EffortChoice
from karox6.chat_features import (
    INIT_PROMPT,
    McpState,
    closest_command,
)
from karox6.chat_images import ImageQueue
from karox6.chat_input import CLEAR_SCREEN, PromptInterrupt, ReadLine
from karox6.chat_jobs import Job, NoModelYet
from karox6.chat_mcp import McpCommand
from karox6.chat_mentions import _MENTION_RE, expand_file_mentions, format_bytes
from karox6.chat_models import ModelChoice
from karox6.chat_questions import Questions
from karox6.chat_render import Renderer
from karox6.chat_reports import Reports
from karox6.chat_skills import SkillList
from karox6.chat_undo import TurnHistory
from karox6.chat_updates import Updates
from karox6.core import events as ev
from karox6.core.digest import brief
from karox6.effort import default_effort
from karox6.tui_text import (
    Palette,
    StatusSnapshot,
    _git_branch,
    _glyphs,
    _plain_text,
    banner_text,
)

if TYPE_CHECKING:
    from types import TracebackType

    from karox6.core.config import SessionConfig
    from karox6.core.session import Session
    from karox6.tools.base import Tool
    from karox6.tui_theme import Theme


class TurnView(Protocol):
    """Live turn presentation used by ChatApp._run_with_display."""

    async def __aenter__(self) -> TurnView: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None: ...

    def write(self, text: str) -> None: ...

    def pause(self) -> contextlib.AbstractAsyncContextManager[None]: ...


Write = Callable[[str], None]
DisplayFactory = Callable[[Write, Callable[[], str], Callable[[], None]], "TurnView | None"]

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
        self.glyph = _glyphs(encoding, legacy_glyphs)
        self._copy_text = copy_to_clipboard or _default_copy_text
        self.effort_base_url = effort_base_url
        self._last_turn_s: float | None = None  # how long the last turn took
        self.extra_tools = list(extra_tools or [])
        self.show_reasoning = False
        self._initialize = initialize
        self._before_turn = before_turn
        self._session_task: asyncio.Task[Session] | None = None
        self._display_factory = display_factory
        self._columns = columns  # terminal width in cells, for text that must not wrap
        self.view = Renderer(self, live, write_block)
        self._display: TurnView | None = None
        self._branch: str | None = None
        self._turn_started = 0.0
        self._phase = ""
        self._active_tools: dict[str, ev.ToolStarted] = {}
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
        self.session: Session
        if initialize is None:
            self.session = self._new_session(**(session_kwargs or {}))
        self.bridge = ChatBridge(self)
        self.bridge_agent_args = list(bridge_agent_args or [])
        self.bridge_env = dict(bridge_env or {})
        # Set while the chat has no model yet: takes the first /setup choice (the caller
        # fills in what the lazy start builds the provider from).
        self.adopt_model: Callable[[Any], None] | None = None
        self._turn_running = False
        self._jobs: list[Job] = []
        self._job_tasks: set[asyncio.Task[None]] = set()
        self._said_running = ""
        self._held: list[str] = []  # what background work said during a turn
        self.on_jobs: Callable[[], None] | None = None  # the full-screen UI: redraw while busy

    # -- lifecycle ------------------------------------------------------------------

    async def _ensure_session(self) -> None:
        if self.adopt_model is not None:
            raise NoModelYet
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
        return fresh

    async def run(self, *, banner: bool = True) -> int:
        """The chat loop. ``banner=False``: the caller has already shown the welcome card
        (the full-screen app puts it into its very first frame)."""
        if banner:
            self.write(self._banner())
        if self.replay_on_start and self.adopt_model is None:  # else: after /setup
            await self._open_resumed()
        if self.snapshots:
            # The first snapshot reads the whole project: start it while the user types.
            # Held here: a task that nothing refers to may be collected before it ends.
            self._warmup = asyncio.ensure_future(self.history.snapshot())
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
                    if await self.command(text) == "quit":
                        break
                    continue
                exit_armed = await self.turn(text) == "cancelled"
            except NoModelYet:
                self._no_model_hint()
        await self.close()
        self.write("\n")
        return 0

    async def close(self) -> None:
        """Stop what the chat started beside it (the bridge and its Tailscale route)."""
        if self.updates.running:
            from karox6 import update

            update.abort()  # kill the update's clone/pip instead of hanging on its timeouts
        if self._job_tasks:
            # A moment to finish and say how it ended (an aborted update fails at once),
            # then whatever still runs is dropped.
            await asyncio.wait(list(self._job_tasks), timeout=JOB_GRACE_S)
        for task in list(self._job_tasks):
            task.cancel()
        for task in list(self._job_tasks):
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

    def _branch_name(self) -> str:
        if self._branch is None:
            self._branch = _git_branch(Path(self.config.workspace))
        return self._branch

    def status_snapshot(self) -> StatusSnapshot:
        """Current state for the full-screen status bar (never forces session init)."""
        cfg = self.config
        ws = Path(cfg.workspace)
        has_session = self._initialize is None and hasattr(self, "session")
        if has_session:
            s = self.session
            used = s.context_tokens() if s.messages else 0
            window = cfg.effective_window(s.window_hint())
            pct = min(round(used / window * 100), 100) if window else 0
            cost = s.cost_usd if cfg.price else None
        else:
            cost = None
            window = cfg.effective_window(None)
            pct = 0
        return StatusSnapshot(
            model=cfg.model or "",  # "": no model yet (shown as "setup")
            workspace_name=ws.name or str(ws),
            branch=self._branch_name(),
            approval_mode=self.approval_mode,
            context_window=window,
            context_pct=pct,
            cost_usd=cost,
            turn_s=(time.monotonic() - self._turn_started)
            if self._turn_running
            else self._last_turn_s,
            update=self.updates.note,
            effort=cfg.reasoning_effort or "",
            effort_default=default_effort(cfg.model or "", self.effort.url()),
        )

    def exit_summary(self) -> str:
        """One-line summary printed to the normal screen after leaving full-screen TUI."""
        if self._initialize is None and hasattr(self, "session"):
            sid = self.session.session_id
            count = len(self.session.messages)
            if count:
                return f"Session {sid} ({count} messages) — resume: karox chat --resume {sid}"
            return f"Session {sid} (empty) — resume previous: karox chat --resume last"
        return "KaroX exited — resume previous: karox chat --resume last"

    def _banner(self) -> str:
        """The welcome card: what runs where, and the keys a new user needs first."""
        cfg = self.config
        return banner_text(
            version=__version__,
            model=cfg.model,
            provider=cfg.provider_name,
            workspace=str(cfg.workspace),
            branch=self._branch_name(),
            approval_mode=self.approval_mode,
            paint=self.paint,
            glyph=self.glyph,
            max_width=self._columns() if self._columns is not None else None,
        )

    # -- turns ----------------------------------------------------------------------

    async def turn(self, text: str, *, label: str | None = None) -> str:
        """Run one user turn with interruptible terminal output. ``label`` is what the
        turn is called in /undo when ``text`` is a built-in prompt (``/init``)."""
        if self.adopt_model is not None:
            raise NoModelYet  # before the progress display starts
        phase = "Preparing session" if self._initialize is not None else "Model thinking"
        return await self._run_with_display(lambda: self._consume(text, label), phase)

    async def _run_with_display(self, action: Callable[[], Awaitable[str]], phase: str) -> str:
        self._turn_started = time.monotonic()
        self._phase = phase
        self._active_tools.clear()
        self.view.had_tools = False
        self.view.streamed_text = False
        ready = asyncio.Event()

        async def consume() -> str:
            await ready.wait()
            return await action()

        worker = asyncio.create_task(consume())

        def interrupt() -> None:
            # Repeated keys during cleanup must not cancel the cleanup itself.
            if not worker.done() and not worker.cancelling():
                self._phase = "Stopping"
                self._active_tools.clear()
                worker.cancel()

        write = self.write
        restore = _trap_sigint(interrupt)
        self._turn_running = True
        try:
            display = (
                self._display_factory(write, self._progress, interrupt)
                if self._display_factory
                else None
            )
            async with display if display is not None else contextlib.nullcontext():
                if display is None:
                    self.write(f"  {self._phase}...\n")
                else:
                    self._display = display
                    self.write = display.write
                ready.set()
                try:
                    return await asyncio.shield(worker)
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        current.uncancel()
                    interrupt()
                    with contextlib.suppress(asyncio.CancelledError):
                        await worker
                    self.view.end_stream()
                    self.write(self.paint("warning", f"{self.glyph['warn']} stopped") + "\n")
                    return "cancelled"
        finally:
            self._turn_running = False
            self._display = None
            self.write = write
            try:
                if not worker.done():
                    interrupt()
                    with contextlib.suppress(asyncio.CancelledError):
                        await worker
            finally:
                restore()
                held, self._held = self._held, []
                for text in held:  # background work that finished during the turn
                    self.write(text)
                self._say_running()

    def _say_running(self) -> None:
        """What the turns left running (a dev server), said when it changed."""
        session = getattr(self, "session", None)
        note = session.jobs.running_note() if session is not None else ""
        if note and note != self._said_running:
            self.write(
                self.paint("dim", f"still running in the background: {_plain_text(note)}") + "\n"
            )
        self._said_running = note

    # -- background work ------------------------------------------------------------

    def jobs(self) -> list[tuple[str, float]]:
        """(what, seconds) of the slow work running now, oldest first."""
        now = time.monotonic()
        return [(job.phase or job.label, now - job.started) for job in self._jobs]

    @contextlib.contextmanager
    def busy(self, label: str) -> Iterator[Job]:
        """Show ``label`` on the activity line while the block runs."""
        job = Job(label, time.monotonic())
        if self.on_jobs is None:  # no activity line (plain or inline mode): one line
            self.write(self.paint("dim", f"{label}...") + "\n")
        self._jobs.append(job)
        self._jobs_changed()
        try:
            yield job
        finally:
            self._jobs.remove(job)
            self._jobs_changed()

    def _jobs_changed(self) -> None:
        if self.on_jobs is not None:
            self.on_jobs()

    def say(self, text: str) -> None:
        """Write from background work: held back while a turn streams its answer."""
        if self._turn_running:
            self._held.append(text)
        else:
            self.write(text)

    def background(self, label: str, work: Callable[[Job], Awaitable[None]]) -> None:
        """Run ``work`` beside the chat: the command returns at once, the activity line
        shows the job, and messages typed meanwhile go to the model as usual."""

        async def run() -> None:
            with self.busy(label) as job:
                try:
                    await work(job)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # said in the chat, never lost in a task
                    self.say(
                        self.paint("red", f"{self.glyph['fail']} {label}: {_plain_text(str(exc))}")
                        + "\n"
                    )

        task = asyncio.ensure_future(run())
        self._job_tasks.add(task)
        task.add_done_callback(self._job_tasks.discard)

    def activity(self) -> tuple[str, float]:
        """What the running turn is doing now, and for how long it has run."""
        elapsed = time.monotonic() - self._turn_started
        phase = self._phase
        if self._active_tools:
            calls = list(self._active_tools.values())
            names = (" ".join(_plain_text(call.name).split())[:80] for call in calls)
            phase = "Running " + ", ".join(dict.fromkeys(names))
            if len(calls) == 1:
                target = _plain_text(brief(calls[0].arguments, 60))
                phase += f" {target}" if target else ""
        return phase, elapsed

    def _progress(self) -> str:
        phase, elapsed = self.activity()
        spin = self.glyph.get("spin", "|/-\\")
        spinner = spin[int(elapsed * 10) % len(spin)]
        return f"{spinner} {elapsed:.1f}s  {phase}"

    async def _consume(self, text: str, label: str | None = None) -> str:
        await self._ensure_session()
        if self._before_turn is not None:
            await self._before_turn(self)
            self._before_turn = None
        prompt = label or text
        images: list[dict[str, str]] = []
        if label is None:
            text, images = self.images.attach(text)
        if label is None and _MENTION_RE.search(text):
            mention = await asyncio.to_thread(expand_file_mentions, text, self.session.workspace)
            for warning in mention.warnings:
                self.write(self.paint("yellow", f"  {_plain_text(warning)}") + "\n")
            items = []
            for rel, path, size, truncated in mention.attached:
                if not truncated:
                    self.session.files.observe(path)
                size_label = f"{format_bytes(size)}{', truncated' if truncated else ''}"
                items.append(f"{_plain_text(rel)} ({size_label})")
            if items:
                self.write(self.paint("dim", "  attached: " + ", ".join(items)) + "\n")
            text = mention.text
        self._phase = "Model thinking"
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
                        self._phase = "Finishing"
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

    # -- pictures -------------------------------------------------------------------

    # -- clipboard ---------------------------------------------------------------------

    # -- undo -----------------------------------------------------------------------

    def _fork(self) -> None:
        old = self.session
        if not old.messages:
            self.write("nothing to fork yet: the conversation is empty\n")
            return
        fresh = self._new_session()
        fresh.take_history(old.messages, old.usage, old.cost_usd, old.session_id)
        self.session = fresh
        self.history.forget()
        self.write(
            f"forked: now in {fresh.session_id}, a copy of {old.session_id} "
            f"({len(fresh.messages)} messages)\n"
            + self.paint("dim", f"  the original is untouched: /resume {old.session_id}")
            + "\n"
        )

    # -- approvals ------------------------------------------------------------------

    # -- commands -------------------------------------------------------------------

    def runs_now(self, line: str) -> bool:
        """Whether ``line`` is a command that can be answered while a turn runs."""
        name = line.strip().partition(" ")[0].lower()
        return name in LIVE_COMMANDS and self._initialize is None and self.adopt_model is None

    async def command(self, line: str) -> str | None:
        name, _, rest = line.partition(" ")
        arg = rest.strip()
        name = name.lower()
        if self.adopt_model is not None:
            # No model yet: the bridge and the plain commands work, the model commands
            # all mean "set one up".
            if name in ("/setup", "/key", "/model", "/models", "/provider"):
                await self.models.first_setup()
                return None
            if name == "/bridge":
                await self.bridge.command(arg)
                return None
        if name in SESSION_COMMANDS:
            await self._ensure_session()
        if name in ("/quit", "/exit", "/q"):
            return "quit"
        if (handler := _HANDLERS.get(name)) is not None:
            done = handler(self, arg)
            if done is not None:
                await done
        elif (skill := self.skills.named(name[1:])) is not None:
            from karox6.skills import expand

            await self._ensure_session()
            await self.turn(expand(skill, arg), label=line.strip())
        else:
            self._unknown_command(name)
        return None

    def _show_help(self) -> None:
        self.write(format_help(self.paint, self.approval_mode) + "\n")

    def _start_new(self) -> None:
        self.session = self._new_session()
        self.history.forget()
        self.write(f"new session {self.session.session_id}\n")

    async def _init(self, arg: str) -> None:
        focus = f"\n\nPay special attention to: {arg}" if arg else ""
        await self.turn(INIT_PROMPT + focus, label="/init" + (f" {arg}" if arg else ""))

    def _set_approval(self, arg: str) -> None:
        if arg in APPROVAL_MODES:
            self.approval_mode = arg
        self.write(f"dangerous commands: {self.approval_mode}\n")

    def _list_sessions(self) -> None:
        from karox6.core.store import recent_sessions

        rows = recent_sessions(self.config.home, workspace=self.config.workspace)
        if not rows:
            self.write("no saved sessions\n")
        for session_id, title in rows:
            mark = "*" if session_id == self.session.session_id else " "
            # A title is the start of a saved message: none of its control
            # sequences may reach the terminal.
            self.write(f"{mark} {session_id}  {self.paint('dim', _plain_text(title))}\n")

    def _resume(self, arg: str) -> None:
        from karox6.core.store import resume_kwargs

        try:
            kwargs = resume_kwargs(
                self.config.home,
                arg or "last",
                exclude=self.session.session_id,
                workspace=self.config.workspace,
            )
        except (ValueError, FileNotFoundError) as exc:
            self.write(self.paint("red", str(exc)) + "\n")
        else:
            self.session = self._new_session(**kwargs)
            self.history.forget()
            count = len(self.session.messages)
            self.view.replay()
            self.write(f"resumed {self.session.session_id} ({count} messages)\n")

    def _set_reasoning(self, arg: str) -> None:
        if arg in ("on", "show", "true", "1"):
            self.show_reasoning = True
        elif arg in ("off", "hide", "false", "0"):
            self.show_reasoning = False
        else:
            self.show_reasoning = not self.show_reasoning
        self.write(f"reasoning {'shown' if self.show_reasoning else 'hidden'}\n")

    def _unknown_command(self, name: str) -> None:
        known = [spec.name for spec in COMMANDS] + list(COMMAND_ALIASES)
        known += [f"/{s.name}" for s in self.skills._all()]
        near = closest_command(name, known)
        meant = f"did you mean {self.paint('cyan', near)}? " if near else ""
        self.write(f"unknown command {name}; {meant}/help lists commands\n")

    def _clear_screen(self) -> None:
        self.view.end_stream()
        # Clear only the visible screen (not scrollback) and keep the active session.
        self.write(CLEAR_SCREEN + self._banner())
        if self._initialize is None and self.session.messages:
            self.write(
                self.paint(
                    "dim",
                    f"session {self.session.session_id} kept "
                    f"({len(self.session.messages)} messages); /new starts fresh",
                )
                + "\n"
            )

    async def _compact(self, keep: str = "") -> None:
        if len(self.session.messages) < 3:
            self.write("nothing to compact yet\n")
            return
        await self._run_with_display(
            functools.partial(self._compact_history, keep), "compacting context"
        )

    async def _compact_history(self, keep: str = "") -> str:
        from karox6.providers.base import ProviderError

        try:
            events = await self.session.compact(emit=self.view.show, keep=keep)
        except ProviderError as exc:
            reason = _plain_text(str(exc))
            message = f"{self.glyph['fail']} compaction failed: {reason}"
            self.write(self.paint("red", message) + "\n")
            return "error"
        if not events:
            self.write("nothing to compact\n")
        return "completed"

    async def _open_resumed(self) -> bool:
        """``--resume``: load the saved session and show its last exchanges. False: it
        could not be loaded (said here once; the next start makes a new session)."""
        self.replay_on_start = False
        try:
            await self._ensure_session()
        except (ValueError, FileNotFoundError) as exc:  # an unknown id: said once here
            self.write(self.paint("red", str(exc)) + "\n")
            return False
        self.view.replay()
        return True

    def _no_model_hint(self) -> None:
        self.write(
            "No model here yet. "
            + self.paint("accent", "/bridge")
            + " lets ChatGPT or Claude in the browser work in this folder; "
            + self.paint("accent", "/setup")
            + " adds a model with its API key.\n"
        )


# /name -> what it does with the text after it; the async ones are awaited.
_HANDLERS: dict[str, Callable[[ChatApp, str], Awaitable[None] | None]] = {
    "/help": lambda app, _: app._show_help(),
    "/clear": lambda app, _: app._clear_screen(),
    "/diff": lambda app, _: show_diff(app),
    "/status": lambda app, _: app.reports.status(),
    "/cost": lambda app, _: app.reports.cost(),
    "/compact": lambda app, arg: app._compact(arg),
    "/new": lambda app, _: app._start_new(),
    "/undo": lambda app, _: app.history.undo(),
    "/redo": lambda app, _: app.history.redo(),
    "/fork": lambda app, _: app._fork(),
    "/skills": lambda app, arg: app.skills.command(arg),
    "/init": lambda app, arg: app._init(arg),
    "/paste": lambda app, _: app.images.paste(to_draft=False),
    "/copy": lambda app, arg: app.reports.copy(arg),
    "/export": lambda app, arg: app.reports.export(arg),
    "/mcp": lambda app, arg: app.mcp_command.command(arg),
    "/sessions": lambda app, _: app._list_sessions(),
    "/resume": lambda app, arg: app._resume(arg),
    "/approve": lambda app, arg: app._set_approval(arg),
    "/key": lambda app, _: app.models.key_command(),
    "/model": lambda app, arg: app.models.model_command(arg),
    "/models": lambda app, arg: app.models.models_command(arg),
    "/provider": lambda app, arg: app.models.provider_command(arg),
    "/setup": lambda app, _: app.models.setup(),
    "/bridge": lambda app, arg: app.bridge.command(arg),
    "/update": lambda app, arg: app.updates.command(arg.lower()),
    "/effort": lambda app, arg: app.effort.command(arg),
    "/reasoning": lambda app, arg: app._set_reasoning(arg.lower()),
}


def _trap_sigint(interrupt: Callable[[], None]) -> Callable[[], None]:
    """While a turn runs, Ctrl+C cancels that turn only, every time.

    asyncio.run cancels the main task on the first SIGINT but raises KeyboardInterrupt on
    the second, which would end the whole chat on the second stopped turn.
    """
    import signal
    import threading

    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGINT)
    try:
        # POSIX: the loop's wakeup fd wakes it whichever thread receives the signal.
        loop.add_signal_handler(signal.SIGINT, interrupt)
    except (NotImplementedError, RuntimeError, ValueError):
        pass  # Windows: no loop signal handlers; a plain handler below
    else:

        def restore_posix() -> None:
            loop.remove_signal_handler(signal.SIGINT)
            signal.signal(signal.SIGINT, previous)

        return restore_posix

    def on_sigint(_signum: int, _frame: Any) -> None:
        loop.call_soon_threadsafe(interrupt)

    try:
        signal.signal(signal.SIGINT, on_sigint)
    except (ValueError, OSError):
        return lambda: None

    def restore() -> None:
        signal.signal(signal.SIGINT, previous)

    return restore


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
