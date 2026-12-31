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
import json
import re
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

from karox6 import __version__
from karox6.chat_bridge import ChatBridge
from karox6.chat_commands import (
    APPROVAL_MODES,
    BUILT_IN_NAMES,
    COMMAND_ALIASES,
    COMMANDS,
    LIVE_COMMANDS,
    SESSION_COMMANDS,
    format_help,
)
from karox6.chat_diff import show_diff
from karox6.chat_features import (
    INIT_PROMPT,
    McpState,
    closest_command,
    diff_preview,
    find_images,
    last_code_block,
    mcp_report,
    picture_chip,
    store_image,
)
from karox6.chat_input import CLEAR_SCREEN, PromptInterrupt, ReadLine, _plain_read
from karox6.chat_mentions import _MENTION_RE, expand_file_mentions, format_bytes
from karox6.chat_models import ModelChoice
from karox6.chat_undo import TurnHistory
from karox6.core import events as ev
from karox6.core.digest import brief, clip, explain_error, is_tool_failure, outcome
from karox6.effort import allowed_text, default_effort, resolve_effort
from karox6.tui_markdown import Markdown
from karox6.tui_text import (
    Palette,
    StatusSnapshot,
    _git_branch,
    _glyphs,
    _k,
    _plain_text,
    banner_text,
    clip_cells,
    open_fence,
)

if TYPE_CHECKING:
    from types import TracebackType

    from karox6.core.config import SessionConfig
    from karox6.core.messages import ToolCall
    from karox6.core.session import Session
    from karox6.tools.base import ApprovalRequest, Tool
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

_EXIT_LINE = re.compile(r"^\[exit code:\s*-?\d+")
_EXIT_CODE = re.compile(r"^\[exit code:\s*(-?\d{1,10})\b", re.MULTILINE)
REPLAY_TURNS = 10  # exchanges a resumed session shows


def _edit_diff_stats(name: str, arguments: str) -> tuple[int, int] | None:
    """Return (added_lines, removed_lines) for edit/apply_patch calls when parseable."""
    base = name.rsplit("/", 1)[-1]
    try:
        data = json.loads(arguments)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if base == "edit":
        old = data.get("old_string")
        new = data.get("new_string")
        if isinstance(old, str) and isinstance(new, str):
            removed = len(old.splitlines()) if old else 0
            added = len(new.splitlines()) if new else 0
            return added, removed
    if base == "apply_patch":
        patch = data.get("patch") or data.get("input")
        if isinstance(patch, str):
            added = sum(
                1 for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++")
            )
            removed = sum(
                1 for ln in patch.splitlines() if ln.startswith("-") and not ln.startswith("---")
            )
            return added, removed
    return None


JOB_GRACE_S = 1.5  # a quit waits this long for background work (an update, the bridge)


@dataclass(slots=True)
class Job:
    """Slow work a command started (an update, the bridge, a provider's model list): the
    activity line shows it with a spinner and its time instead of a silent wait."""

    label: str  # "checking for updates"
    started: float
    phase: str = ""  # its latest step, shown instead of the label when set


class NoModelYet(Exception):
    """The chat runs without a model (the first start chose /bridge only): a task or a
    command that needs the agent says how to add one instead of failing."""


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
        self._write_block = write_block  # (collapsed, expanded): Ctrl+O switches them
        self._live = live  # shows the line of the answer still being streamed
        self._copy_text = copy_to_clipboard or _default_copy_text
        self.effort_base_url = effort_base_url
        self._md = Markdown(self.paint, self.glyph, columns)
        self._last_turn_s: float | None = None  # how long the last turn took
        self.extra_tools = list(extra_tools or [])
        self.show_reasoning = False
        self._stream: str | None = None  # "text" | "reasoning" while a delta stream is open
        self._streamed_text = False
        self._stream_newline = False
        self._text_before_tools = False  # the model wrote text: a gap before tool lines
        self._last_retry = ""  # the last retry reason written (repeats stay on the activity line)
        self._flagged = ""  # the server flagged the turn's last reply as broken
        self._initialize = initialize
        self._before_turn = before_turn
        self._session_task: asyncio.Task[Session] | None = None
        self._display_factory = display_factory
        self._columns = columns  # terminal width in cells, for text that must not wrap
        self._display: TurnView | None = None
        self._branch: str | None = None
        self._turn_started = 0.0
        self._phase = ""
        self._active_tools: dict[str, ev.ToolStarted] = {}
        self._had_tools = False
        self._error_shown = False  # this turn's error line is on screen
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
        self._pending_images: list[Path] = []  # pictures waiting for the next message
        self._next_images: list[Path] | None = None  # set: a sent message's own pictures
        # Pictures a command attached (/paste, or a sent command's draft pictures): they go
        # with the next message whatever its draft holds.
        self._carried: list[Path] = []
        self.session: Session
        if initialize is None:
            self.session = self._new_session(**(session_kwargs or {}))
        self.bridge = ChatBridge(self)
        self.bridge_agent_args = list(bridge_agent_args or [])
        self.bridge_env = dict(bridge_env or {})
        # Set while the chat has no model yet: takes the first /setup choice (the caller
        # fills in what the lazy start builds the provider from).
        self.adopt_model: Callable[[Any], None] | None = None
        self._read_secret = read_secret or self._read_answer
        self._question_lock = asyncio.Lock()
        self._turn_running = False
        self._jobs: list[Job] = []
        self._job_tasks: set[asyncio.Task[None]] = set()
        self._said_running = ""
        self._held: list[str] = []  # what background work said during a turn
        self.on_jobs: Callable[[], None] | None = None  # the full-screen UI: redraw while busy
        self.update_source: Any = None  # karox6.update.Source (None: the default)
        self.update_note = ""  # "6.0.0.dev41" when the background check found it
        self._updating = False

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
            approver=self._approve,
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
            if self._next_images is not None and (not text or text.startswith("/")):
                # A command takes no pictures: they go with the next message.
                self._carried += self._next_images
                self._next_images = None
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
        if self._updating:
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
            update=self.update_note,
            effort=cfg.reasoning_effort or "",
            effort_default=default_effort(cfg.model or "", self._effort_url()),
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
        self._had_tools = False
        self._streamed_text = False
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
                    self._end_stream()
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
            text, images = self._attach_images(text)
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
                    self.render(event)
                    count += 1
                    if count % 32 == 0:
                        await asyncio.sleep(0)
        finally:
            if not recorded:  # stopped or failed part-way: recorded in the background
                self.history.finish(record)
        return status

    # -- pictures -------------------------------------------------------------------

    def _attach_images(self, text: str) -> tuple[str, list[dict[str, str]]]:
        """Pictures for this message: the ones waiting from /paste, then the ones its
        text names. Each is copied into the session; the text keeps an [image N] mark."""
        if self._next_images is not None:  # its own pictures: the draft's stay put
            pending, self._next_images = self._next_images, None
        else:
            pending, self._pending_images = self._pending_images, []
        pending, self._carried = [*self._carried, *pending], []
        found = find_images(text, self.session.workspace, already=len(pending))
        for warning in found.warnings:
            self.write(self.paint("yellow", f"  {_plain_text(warning)}") + "\n")
        images: list[dict[str, str]] = []
        labels: list[str] = []
        for path in [*pending, *found.paths]:
            try:
                labels.append(picture_chip(path, len(labels) + 1))
                images.append(store_image(self.session.store.dir, path))
            except OSError as exc:
                labels.pop()
                self.write(self.paint("yellow", f"  skipped {path.name} ({exc})") + "\n")
        if labels:
            self.write(self.paint("dim", "  " + " ".join(labels)) + "\n")
        return found.text, images

    async def paste_image(self, *, to_draft: bool = True) -> None:
        """Alt+V / Ctrl+V (``to_draft``) or ``/paste``: keep the clipboard's picture for
        the next message."""
        from karox6.clipboard import ClipboardError, grab_image, in_daemon_thread

        if self.adopt_model is not None:  # Alt+V / Ctrl+V come here outside the command loop
            self._no_model_hint()
            return
        await self._ensure_session()
        # Not into the middle of a streamed answer: its chip is in the input box already.
        tell = self.say if self._stream == "text" else self.write
        number = len(self._pending_images) + len(self._carried) + 1
        stamp = time.strftime("%H%M%S")
        target = (
            self.session.store.dir
            / "images"
            / f"clipboard-{stamp}-{number}-{uuid.uuid4().hex[:8]}.png"
        )
        try:
            path = await in_daemon_thread(grab_image, target)
        except ClipboardError as exc:
            tell(self.paint("yellow", f"  {exc}") + "\n")
            return
        except OSError as exc:
            tell(self.paint("red", f"  cannot read the clipboard: {exc}") + "\n")
            return
        (self._pending_images if to_draft else self._carried).append(path)
        if self.session.model().vision is False:
            tell(
                self.paint("yellow", f"  {self.config.model} takes no pictures: ")
                + self.paint("yellow", "it gets a note instead (models.json in the KaroX home)")
                + "\n"
            )
        tell(
            self.paint("dim", f"  {picture_chip(path, number)} — goes with your ")
            + self.paint("dim", "next message (/paste or Ctrl+V adds another)")
            + "\n"
        )

    # -- clipboard ---------------------------------------------------------------------

    def images_for_next(self, images: list[Path]) -> None:
        """The line read next was sent with these pictures: it takes them instead of
        the ones in the draft being typed now."""
        self._next_images = list(images)

    @property
    def pending_images(self) -> list[Path]:
        """The pictures waiting to go with the next message (the UI shows their chips)."""
        return self._pending_images

    @property
    def carried_images(self) -> list[Path]:
        """Pictures a command attached; they go with the next message too."""
        return self._carried

    async def _copy(self, arg: str) -> None:
        """``/copy``, ``/copy code``, ``/copy N``: an answer or its last code block
        onto the system clipboard (drag-selecting text copies any piece of it)."""
        from karox6.clipboard import ClipboardError, in_daemon_thread

        session = getattr(self, "session", None)
        answers = [
            m.content.rstrip()
            for m in (session.messages if session is not None else [])
            if m.role == "assistant" and m.content.strip()
        ]
        low = arg.lower()
        if low == "code":
            if not answers:
                self.write("nothing to copy yet\n")
                return
            text = last_code_block(answers[-1])
            if text is None:
                self.write("the last answer has no code block\n")
                return
            what = "code block"
        else:
            if low and not (low.isascii() and low.isdigit() and len(low) <= 9):
                self.write("usage: /copy, /copy code or /copy N\n")
                return
            n = int(low) if low else 1
            if n < 1 or n > len(answers):
                if answers:
                    self.write(f"there is no answer {n} (only {len(answers)} so far)\n")
                else:
                    self.write("nothing to copy yet\n")
                return
            text = answers[-n]
            what = f"answer {n}" if n > 1 else "answer"
        try:
            how = await in_daemon_thread(self._copy_text, text)
        except ClipboardError as exc:
            self.write(self.paint("yellow", f"  {exc}") + "\n")
            return
        via = " via OSC 52" if how == "osc52" else ""
        self.write(self.paint("dim", f"  copied {len(text)} chars ({what}){via}") + "\n")

    # -- undo -----------------------------------------------------------------------

    def replay_history(self, turns: int = REPLAY_TURNS) -> None:
        """A resumed session: its last ``turns`` exchanges as they looked when they ran
        (messages, answers, one line per tool call), so the user sees where it stopped."""
        p, g = self.paint, self.glyph
        messages = [m for m in self.session.messages if m.role != "system"]
        asked = [i for i, m in enumerate(messages) if m.role == "user" and not m.meta.get("kind")]
        if not asked:
            return
        start = asked[-turns] if len(asked) > turns else 0
        if start:
            self.write(p("muted", f"… {start} earlier messages not shown") + "\n")
        calls: dict[str, ToolCall] = {}
        for m in messages[start:]:
            if m.role == "user":
                if m.meta.get("kind") in (None, "compaction"):
                    lines = _plain_text(m.content).split("\n")
                    if m.meta.get("kind"):
                        lines = ["(summary of the earlier conversation)"]
                    self._end_stream()
                    head = p("accent+bold", g["prompt"]) + p("user", lines[0])
                    rest = [p("muted", g["more"]) + p("user", line) for line in lines[1:]]
                    self.write("\n".join([head, *rest]) + "\n")
            elif m.role == "assistant":
                if m.content.strip():
                    self.render(ev.AssistantMessage(step=0, text=m.content))
                for call in m.tool_calls:
                    calls[call.id] = call
                    self.render(ev.ToolStarted(call.id, call.name, call.arguments))
            elif m.role == "tool":
                made = calls.pop(m.tool_call_id or "", None)
                name = made.name if made is not None else (m.name or "tool")
                # The exit code is not stored with the message: its marker line tells it,
                # so a failed command shows as failed again.
                codes = _EXIT_CODE.findall(m.content)
                meta = {"exit_code": int(codes[-1])} if codes else {}
                finished = ev.ToolFinished(
                    m.tool_call_id or "", name, m.is_error, m.content, -1, meta=meta
                )
                self.render(finished)
        self._end_stream()
        self._active_tools.clear()  # calls the history has no result for
        self._had_tools = False

    def _export(self, arg: str) -> None:
        from karox6.chat_features import conversation_markdown

        session = self.session
        if not any(m.role == "user" for m in session.messages):
            self.write("nothing to export yet\n")
            return
        target = Path(arg).expanduser() if arg else Path(f"karox-{session.session_id}.md")
        if not target.is_absolute():
            target = Path(self.config.workspace) / target
        title = f"KaroX session {session.session_id} ({self.config.model})"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(conversation_markdown(session.messages, title), encoding="utf-8")
        except OSError as exc:
            self.write(self.paint("red", f"cannot write {target}: {exc}") + "\n")
            return
        self.write(f"exported to {_plain_text(str(target))}\n")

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

    def render(self, event: ev.Event) -> None:
        p, g = self.paint, self.glyph
        if isinstance(event, ev.TextDelta):
            self._open("text")
            self._phase = "Model responding"
            self._streamed_text = True
            text = _plain_text(event.text)
            done = self._md.feed(text)
            if done:
                self.write(done)
                self._stream_newline = done.endswith("\n")
            if self._live is not None:
                self._live(self._md.partial())
            return
        if isinstance(event, ev.ReasoningDelta):
            self._phase = "Model thinking"
            if self.show_reasoning:
                self._open("reasoning")
                text = _plain_text(event.text)
                self.write(p("muted+italic", text))
                if text:
                    self._stream_newline = text.endswith("\n")
            return
        if isinstance(event, ev.AssistantMessage):
            if event.text and not self._streamed_text:
                self._open("text")
                text = self._md.feed(_plain_text(event.text).rstrip() + "\n") + self._md.flush()
                self.write(text)
                self._stream_newline = text.endswith("\n")
            self._streamed_text = False
            self._end_stream()
            return
        if isinstance(event, ev.UsageUpdate | ev.RunStarted):
            self._last_retry = ""  # a reply came (or a new turn): a new refusal is news
            self._flagged = event.flagged if isinstance(event, ev.UsageUpdate) else ""
        if isinstance(
            event, ev.UsageUpdate | ev.RunStarted | ev.ApprovalRequested | ev.ApprovalResolved
        ):
            return
        self._end_stream()
        if isinstance(event, ev.ToolStarted):
            self._active_tools[event.call_id] = event
        elif isinstance(event, ev.ToolFinished):
            self._render_tool_finished(event)
        elif isinstance(event, ev.Retry):
            self._streamed_text = False
            self._phase = f"Retrying model (attempt {event.attempt})"
            error = clip(_plain_text(explain_error(event.error)[0]), 140)
            # The same refusal again (a busy provider answers 429 a dozen times): one line
            # says it, the activity line counts the attempts.
            if error != self._last_retry:
                self._last_retry = error
                self.write(
                    p("warning", f"  {g['warn']} retry {event.attempt}")
                    + p("muted", f" in {event.delay_s:.0f}s: {error}")
                    + "\n"
                )
        elif isinstance(event, ev.Notice):
            self.write(p("warning", f"  [{event.kind}] {_plain_text(event.text)}") + "\n")
        elif isinstance(event, ev.Compacted):
            self.write(
                p(
                    "muted",
                    f"  context compacted ({event.mode}): "
                    f"{event.tokens_before} -> {event.tokens_after} tokens",
                )
                + "\n"
            )
        elif isinstance(event, ev.ErrorEvent):
            line, hint = explain_error(event.message)
            self.write(p("error", f"{g['fail']} error: {_plain_text(line)}") + "\n")
            if hint:
                self.write(p("accent", f"  {g['arrow']} ") + p("muted", hint) + "\n")
            self._error_shown = True
        elif isinstance(event, ev.RunFinished):
            self._phase = "Finishing"
            self._last_turn_s = event.elapsed_s
            self.write(self._footer(event) + "\n")
            if event.status == "completed" and (self._flagged or open_fence(event.final_text)):
                self.write(
                    self.paint(
                        "muted",
                        "  the answer may have been cut off by the provider; "
                        'say "continue" to get the rest',
                    )
                    + "\n"
                )
            self._error_shown = False

    def _render_tool_finished(self, event: ev.ToolFinished) -> None:
        if self._text_before_tools:
            self.write("\n")  # the model's words, then a gap, then what it ran
            self._text_before_tools = False
        start = self._active_tools.pop(event.call_id, None)
        self._phase = "Model thinking"
        self._had_tools = True
        p, g = self.paint, self.glyph
        name = " ".join(_plain_text(event.name).split())[:80]
        target = _plain_text(brief(start.arguments)) if start is not None else ""
        pad = "    " if "/" in name else ""  # a subagent's call
        failed = is_tool_failure(event)
        bullet = p("error" if failed else "success", g["tool"])
        # The tool line steps back (muted name and target): the model's own words stay
        # the brightest text on screen; the bullet keeps the success / failure colour.
        head = f"{pad}{bullet} {p('muted+bold', name)}" + (
            f" {p('muted', target)}" if target else ""
        )
        mark = p("error", g["fail"]) if failed else p("success", g["ok"])
        stats = (
            _edit_diff_stats(event.name, start.arguments)
            if start is not None and not failed
            else None
        )
        if stats is None:
            summary = _plain_text(outcome(event)).replace(" · ", g["dot"])
            detail = p("error" if failed else "muted", summary)
        else:
            detail = self._paint_diff_stats(*stats)
        # A replayed call (duration -1) took no time now: no duration shown.
        took = (
            p("muted", f"{g['dot']}{event.duration_ms / 1000:.1f}s")
            if event.duration_ms >= 0
            else ""
        )
        line = f"{head}  {mark}" + (f" {detail}" if detail else "") + f"{took}\n"
        short = [line]
        full = [line]
        if start is not None and not failed:
            # What the edit changed, right under its line (the whole change: /diff).
            colors = {"-": "error+del_bg", "+": "success+add_bg", "…": "muted"}
            # Tinted lines run to the edge, as a diff viewer draws them: "erase to the end
            # of the line" paints the rest in the current background.
            tinted = bool(p.enabled and p.theme.sgr("add_bg"))

            def row(kind: str, text: str) -> str:
                fill = "\x1b[K" if tinted and kind != "…" else ""
                return f"{pad}  {p(colors[kind], text + fill)}\n"

            short += [row(*r) for r in diff_preview(event.name, start.arguments, event.meta)]
            full += [row(*r) for r in diff_preview(event.name, start.arguments, event.meta, 400)]
        output = self._tool_output_lines(event)
        if output and len(full) == 1:
            shown = output[-200:]
            lead = f"{pad}  {p('subtle', g['result'])}"
            rest = f"{pad}    "
            if len(output) > len(shown):
                full.append(lead + p("muted", f"… {len(output) - len(shown)} earlier lines") + "\n")
                lead = rest
            for n, text in enumerate(shown):
                full.append((lead if n == 0 else rest) + p("muted", text) + "\n")
            if self._write_block is not None:
                count = f"{len(output)} line{'s' if len(output) != 1 else ''}"
                short.append(f"{pad}  " + p("subtle", f"… {count} (ctrl+o to expand)") + "\n")
        if self._write_block is not None and full != short:
            self._write_block("".join(short), "".join(full))
        else:
            self.write("".join(short))

    def _tool_output_lines(self, event: ev.ToolFinished) -> list[str]:
        """The output worth expanding under a tool's line: a command's output, or the
        rest of an error. Reads, searches and listings stay one line."""
        base = event.name.rsplit("/", 1)[-1]
        shell = base in ("bash", "shell", "powershell", "pwsh", "job_output")
        if not shell and not is_tool_failure(event):
            return []
        # clip_cells, not digest.clip: that one squeezes whitespace for one-line
        # summaries and flattened the indentation of code and diffs here.
        lines = [
            clip_cells(_plain_text(line.expandtabs(4)).rstrip(), 400)
            for line in event.output.strip("\n").splitlines()
        ]
        lines = [line for line in lines if line.strip() and not _EXIT_LINE.match(line)]
        return lines if len(lines) > 1 else []  # one line: the summary shows it

    def _paint_diff_stats(self, added: int, removed: int) -> str:
        return f"{self.paint('green', f'+{added}')} {self.paint('red', f'-{removed}')}"

    def _footer(self, event: ev.RunFinished) -> str:
        # this turn's numbers: the session's totals made a later turn look like it had
        # changed files it never touched (and spent every earlier turn's tokens)
        usage = event.run_usage or event.usage
        files = event.files_changed if event.run_files is None else event.run_files
        g = self.glyph
        parts = [
            f"{event.steps} steps",
            f"{event.elapsed_s:.0f}s",
            f"{_k(usage.get('input_tokens', 0))} in / {_k(usage.get('output_tokens', 0))} out",
        ]
        cost = event.run_cost_usd if event.run_usage else event.cost_usd
        if cost is not None:
            parts.append(f"${cost:.4f}")
        if files:
            count = len(files)
            outside = sum(1 for f in files if Path(f).is_absolute())
            text = f"{count} file{'s' if count != 1 else ''} changed"
            if outside:
                text += f", {outside} outside the workspace"
            parts.append(f"{text} (/diff)")
        done = event.status == "completed"
        head = self.paint(
            "success" if done else "warning", f"{g['ok'] if done else g['warn']} {event.status}"
        )
        reason = ""
        if event.reason and not done and not self._error_shown:
            # (an error was just printed in full above the footer: not twice)
            reason = f" {clip(_plain_text(explain_error(event.reason)[0]), 160)}"
        return f"{head}{reason}" + self.paint("muted", g["dot"] + g["dot"].join(parts).strip())

    def _open(self, kind: str) -> None:
        if self._stream != kind:
            self._end_stream()
            if kind == "text" and self._had_tools:
                self.write("\n")
                self._had_tools = False
            self._stream = kind
            if kind == "reasoning":
                self.write(self.paint("muted+italic", "thinking: "))

    def _end_stream(self) -> None:
        if self._stream is not None:
            if self._stream == "text":
                self._text_before_tools = True
                rest = self._md.flush()
                if self._live is not None:
                    self._live("")
                if rest:
                    self.write(rest)
                    self._stream_newline = rest.endswith("\n")
            if not self._stream_newline:
                self.write("\n")
            self._stream = None
            self._stream_newline = False

    # -- approvals ------------------------------------------------------------------

    async def _read_question(self, reader: ReadLine, prompt: str) -> str:
        try:
            if self._display is None:
                return await reader(prompt)
            async with self._display.pause():
                return await reader(prompt)
        except KeyboardInterrupt:
            if not self._turn_running:
                raise
            self._phase = "Stopping"
            self._active_tools.clear()
            raise asyncio.CancelledError from None

    async def read_answer(self, prompt: str) -> str:
        return await self._read_question(self._read_answer, prompt)

    async def read_secret(self, prompt: str) -> str:
        return await self._read_question(self._read_secret, prompt)

    async def _approve(self, request: ApprovalRequest) -> bool:
        async with self._question_lock:
            return await self._ask_approval(request)

    async def _ask_approval(self, request: ApprovalRequest) -> bool:
        if self.approval_mode == "allow":
            return True
        self._end_stream()
        if self._read_answer is _plain_read and not sys.stdin.isatty():
            # The next line of piped input is a message, not an answer to this.
            self.write(
                self.paint("yellow", f"  refused: {_plain_text(request.summary)[:160]}")
                + self.paint("dim", " (nobody to ask; --approve-dangerous allow runs it)")
                + "\n"
            )
            return False
        if self.approval_mode == "deny":
            self.write(
                self.paint("yellow", f"  refused: {_plain_text(request.summary)[:160]}")
                + self.paint("dim", " (/approve ask to be asked)")
                + "\n"
            )
            return False
        self.write(
            self.paint("yellow", f"! {_plain_text(request.reason)}")
            + f"\n  rule: {_plain_text(request.rule)}\n  command: {_plain_text(request.summary)}\n"
        )
        try:
            answer = (await self.read_answer("  Run it? [y/N/a = always] ")).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        if answer in ("a", "always"):
            self.approval_mode = "allow"
            return True
        return answer in ("y", "yes")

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
        elif (skill := self._skill_named(name[1:])) is not None:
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

    def _mcp(self, arg: str) -> None:
        verb, _, server = arg.partition(" ")
        if verb in ("login", "logout") and server.strip():
            self._mcp_sign_in(server.strip(), out=verb == "logout")
        else:
            self.write(mcp_report(self.mcp, self.paint, self.glyph, arg))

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
            self.replay_history()
            self.write(f"resumed {self.session.session_id} ({count} messages)\n")

    def _set_effort(self, arg: str) -> None:
        if arg:
            try:
                effort, note = resolve_effort(
                    arg,
                    self.config.provider_name,
                    self.config.model,
                    self.config.model_efforts,
                    self._effort_url(),
                )
            except ValueError as exc:
                self.write(self.paint("yellow", str(exc)) + "\n")
                return
            # The session reads the config at its next request.
            self.config.reasoning_effort = effort
            self.config.effort_chosen = True
            if note:
                self.write(note + "\n")
        self._show_effort()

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
        known += [f"/{s.name}" for s in self._all_skills()]
        near = closest_command(name, known)
        meant = f"did you mean {self.paint('cyan', near)}? " if near else ""
        self.write(f"unknown command {name}; {meant}/help lists commands\n")

    def _effort_url(self) -> str | None:
        return getattr(self.provider, "base_url", None) or getattr(self, "effort_base_url", None)

    def _show_effort(self) -> None:
        now = self.config.reasoning_effort or "provider default"
        self.write(f"reasoning effort: {now}\n")
        allowed = allowed_text(
            self.config.provider_name,
            self.config.model,
            self.config.model_efforts,
            self._effort_url(),
        )
        self.write(self.paint("dim", f"  {allowed}") + "\n")

    def _all_skills(self) -> list[Any]:
        """Skills and slash commands found now (a skill added during the chat counts)."""
        from karox6.skills import discover

        if not self.config.skills:
            return []
        from karox6.core.prompt import _git_root

        workspace = self.config.workspace
        try:
            found = discover(
                workspace, self.config.home, git_root=_git_root(workspace), commands=True
            )
        except OSError:
            return []
        return [s for s in found if f"/{s.name}" not in BUILT_IN_NAMES]

    def _skill_named(self, name: str) -> Any:
        low = name.lower()
        return next((s for s in self._all_skills() if s.name == low), None)

    def _show_skills(self, arg: str) -> None:
        found = self._all_skills()
        needle = arg.lower()
        if needle:
            found = [s for s in found if needle in s.name or needle in s.description.lower()]
        if not found:
            where = ".karox/skills, .claude/skills, ~/.karox6/skills, ~/.claude/skills"
            self.write(f"no skills found ({where}; `karox plugin install` adds more)\n")
            return
        width = min(max(len(s.name) for s in found) + 2, 34)
        for s in found:
            kind = "command" if s.kind == "command" else s.source
            screen = self._columns() if self._columns else 100
            text = clip(s.description, max(screen - width - 16, 30))
            self.write(
                f"  {self.paint('cyan', ('/' + s.name).ljust(width))}"
                f"{self.paint('muted', kind.ljust(12))} {text}\n"
            )
        self.write(
            self.paint("muted", "  the model loads one when a task fits; /NAME [ARGS] sends it")
            + "\n"
        )

    async def _update(self, arg: str) -> None:
        """/update: what `karox update` does, beside the chat. Its steps show on the
        activity line; the outcome is written when it is done."""
        from karox6 import update

        if self._updating:
            self.write("an update is already running (see the line above the input)\n")
            return
        if arg not in ("", "check", "force"):
            self.write(
                self.paint("red", f"unknown /update argument {arg!r}")
                + self.paint("dim", " — /update, /update check or /update force")
                + "\n"
            )
            return
        source = self.update_source or update.Source.from_settings()
        self._updating = True
        label = "checking for updates" if arg == "check" else "updating KaroX"
        update.arm()  # before it is scheduled: a quit right after it still aborts it
        self.background(label, lambda job: self._run_update(job, source, arg))
        if self.on_jobs is not None:  # else busy() has said it in plain text
            self.write(self.paint("dim", f"{label}... (the chat stays free meanwhile)") + "\n")

    async def _run_update(self, job: Job, source: Any, arg: str) -> None:
        from concurrent.futures import ThreadPoolExecutor

        from karox6 import update

        loop = asyncio.get_running_loop()
        steps: list[str] = []

        def out(line: str) -> None:
            # Updater lines carry remote bytes (commit subjects, git/pip stderr): strip
            # terminal controls so a hostile repo cannot write CSI/OSC into the chat.
            text = " ".join(_plain_text(line).split())
            steps.append(text)
            if text:
                loop.call_soon_threadsafe(setattr, job, "phase", f"{job.label}: {text}")

        try:
            # Its own one-thread pool: run_update is minutes of subprocess work and
            # asyncio.to_thread's threads are non-daemon, so a quit would hang on them.
            # close() calls update.abort() to kill the clone/pip it is sitting inside.
            pool = ThreadPoolExecutor(1, thread_name_prefix="karox6-update")
            try:
                result = await loop.run_in_executor(
                    pool,
                    lambda: update.run_update(
                        source,
                        out,
                        force=arg == "force",
                        check_only=arg == "check",
                        armed=True,
                    ),
                )
            finally:
                # A quit cancels this wait: the thread ends once abort() has killed
                # its git/pip, and the event loop never blocks on it meanwhile.
                pool.shutdown(wait=False)
        except update.UpdateError as exc:
            # The steps it got through say where it stopped.
            tail = "".join(self.paint("dim", f"  {line}") + "\n" for line in steps[-6:])
            self.say(
                tail
                + self.paint("red", f"{self.glyph['fail']} update failed: {_plain_text(str(exc))}")
                + "\n"
            )
            return
        finally:
            self._updating = False
        lines = update.describe(result)
        color = "green" if result.status in ("updated", "current") else "yellow"
        text = self.paint(color, lines[0]) + "\n"
        text += "".join(self.paint("dim", line) + "\n" for line in lines[1:])
        if result.status == "updated":
            self.update_note = ""
            text += (
                self.paint("bold", f"restart KaroX to use {_plain_text(result.new_version)}")
                + self.paint("dim", " (/quit, then karox; --continue resumes this session)")
                + "\n"
            )
        elif result.status == "available":
            text += self.paint("dim", "/update installs it") + "\n"
        self.say(text)

    def notice_update(self, version: str) -> None:
        """The background check found a newer version: one line, never during a turn."""
        version = _plain_text(version)  # parsed out of the remote repo's __init__.py
        self.update_note = version
        if not self._turn_running:
            self.write(self.paint("cyan", f"version {version} is available: /update") + "\n")

    def _clear_screen(self) -> None:
        self._end_stream()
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
            events = await self.session.compact(emit=self.render, keep=keep)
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
        self.replay_history()
        return True

    def _no_model_hint(self) -> None:
        self.write(
            "No model here yet. "
            + self.paint("accent", "/bridge")
            + " lets ChatGPT or Claude in the browser work in this folder; "
            + self.paint("accent", "/setup")
            + " adds a model with its API key.\n"
        )

    def _mcp_sign_in(self, name: str, *, out: bool) -> None:
        """``/mcp login SERVER``: the browser signs in while the chat goes on."""
        from karox6 import plugins
        from karox6.mcp import signin
        from karox6.mcp.client import McpClientError, configured_servers, expand_vars, server_url

        home = self.config.home
        path = self.mcp.path if self.mcp is not None else home / "mcp.json"
        servers = {**plugins.mcp_servers(home, warn=lambda _text: None)}
        servers |= configured_servers(path) if path is not None else {}
        spec = servers.get(name) or {}
        if not spec.get("url"):
            known = ", ".join(n for n, s in servers.items() if s.get("url")) or "none"
            self.write(f"no MCP server with a url named {_plain_text(name)}; there are: {known}\n")
            return
        try:
            url = server_url(spec)
            client = {
                key: expand_vars(value) if isinstance(value, str) else value
                for key, value in (spec.get("oauth") or {}).items()
            }
        except McpClientError as exc:
            self.write(self.paint("red", str(exc)) + "\n")
            return
        if out:
            gone = signin.forget_grant(home, url)
            self.write(f"{name}: {'signed out' if gone else 'was not signed in'}\n")
            return

        async def work(_job: Job) -> None:
            await signin.sign_in(
                url, home, client_spec=client, say=lambda line: self.say(_plain_text(line) + "\n")
            )
            done = self.paint("green", f"{self.glyph['ok']} signed in to {name}")
            self.say(f"{done}; its tools are there after a restart of the chat\n")

        self.background(f"signing in to {name}", work)

    def _context_summary(self, *, with_threshold: bool = False) -> str:
        used = self.session.context_tokens() if self.session.messages else 0
        window = self.config.effective_window(self.session.window_hint())
        pct = min(round(used / window * 100), 100) if window else 0
        base = f"{_k(used)} / {_k(window)} ({pct}%)"
        if with_threshold:
            return f"{base}, compacts at {_k(self.session._threshold())}"
        return base

    def _show_status(self) -> None:
        s = self.session
        usage = s.usage.to_dict()
        lines = [
            f"session    {s.session_id}",
            f"model      {self.config.model} ({self.config.provider_name})",
            f"knows      {s.model().describe()}",
            f"workspace  {s.workspace}",
            f"messages   {len(s.messages)}",
            f"context    {self._context_summary()}",
            f"tokens     {usage.get('input_tokens', 0)} in "
            f"({usage.get('cached_tokens', 0)} cached) / "
            f"{usage.get('output_tokens', 0)} out",
            f"dangerous  {self.approval_mode}",
        ]
        if self.config.price:
            lines.append(f"cost       ${s.cost_usd:.4f}")
        bridge = self.bridge.instance
        if bridge is not None and bridge.running():
            # not the whole address: it ends with the key to this computer
            host = urlsplit(bridge.url or "").hostname or "starting"
            lines.append(f"bridge     {bridge.mode} {host} (/bridge url shows the address)")
        self.write("\n".join(lines) + "\n")

    def _show_cost(self) -> None:
        s = self.session
        u = s.usage
        total = u.input_tokens + u.output_tokens
        lines = [
            f"model      {self.config.model} ({self.config.provider_name})",
            f"requests   {u.requests}",
            f"input      {u.input_tokens:,} ({u.cached_tokens:,} cached)",
            f"output     {u.output_tokens:,} ({u.reasoning_tokens:,} reasoning)",
            f"total      {total:,} tokens",
            f"context    {self._context_summary(with_threshold=True)}",
        ]
        if self.config.price:
            lines.append(f"cost       ${s.cost_usd:.4f}")
        else:
            lines.append(
                "cost       "
                + self.paint("dim", "not configured (set --price-input / --price-output)")
            )
        self.write("\n".join(lines) + "\n")


# /name -> what it does with the text after it; the async ones are awaited.
_HANDLERS: dict[str, Callable[[ChatApp, str], Awaitable[None] | None]] = {
    "/help": lambda app, _: app._show_help(),
    "/clear": lambda app, _: app._clear_screen(),
    "/diff": lambda app, _: show_diff(app),
    "/status": lambda app, _: app._show_status(),
    "/cost": lambda app, _: app._show_cost(),
    "/compact": lambda app, arg: app._compact(arg),
    "/new": lambda app, _: app._start_new(),
    "/undo": lambda app, _: app.history.undo(),
    "/redo": lambda app, _: app.history.redo(),
    "/fork": lambda app, _: app._fork(),
    "/skills": lambda app, arg: app._show_skills(arg),
    "/init": lambda app, arg: app._init(arg),
    "/paste": lambda app, _: app.paste_image(to_draft=False),
    "/copy": lambda app, arg: app._copy(arg),
    "/export": lambda app, arg: app._export(arg),
    "/mcp": lambda app, arg: app._mcp(arg),
    "/sessions": lambda app, _: app._list_sessions(),
    "/resume": lambda app, arg: app._resume(arg),
    "/approve": lambda app, arg: app._set_approval(arg),
    "/key": lambda app, _: app.models.key_command(),
    "/model": lambda app, arg: app.models.model_command(arg),
    "/models": lambda app, arg: app.models.models_command(arg),
    "/provider": lambda app, arg: app.models.provider_command(arg),
    "/setup": lambda app, _: app.models.setup(),
    "/bridge": lambda app, arg: app.bridge.command(arg),
    "/update": lambda app, arg: app._update(arg.lower()),
    "/effort": lambda app, arg: app._set_effort(arg),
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
