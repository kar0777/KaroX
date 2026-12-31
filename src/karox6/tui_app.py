"""Full-screen terminal UI built with prompt_toolkit's Application.

Keeps ChatApp's logic untouched by implementing its injected I/O callables
(``write``, ``read_line``, ``read_answer``, ``read_secret``) and ``display_factory``
over one persistent alternate-screen ``Application``.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import sys
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer, ThreadedCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.history import History
from prompt_toolkit.input import Input
from prompt_toolkit.layout import (
    Layout,
)
from prompt_toolkit.output import ColorDepth, Output
from prompt_toolkit.widgets import SearchToolbar

from karox6.chat_completer import build_completer
from karox6.chat_input import build_history
from karox6.tui import ChatApp
from karox6.tui_completion import CompletionBuffer
from karox6.tui_dialogs import Dialogs
from karox6.tui_draft import Draft, _command_output
from karox6.tui_input import coalescing_input
from karox6.tui_keys import KeyMap
from karox6.tui_layout import ScreenLayout, _build_style
from karox6.tui_text import (
    _git_branch,
    _glyphs,
)
from karox6.tui_theme import Theme
from karox6.tui_transcript import _TranscriptControl

if TYPE_CHECKING:
    from karox6.splash import Splash


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


class _FullScreenTurnView:
    """Lightweight TurnView binding ChatApp turns to the persistent FullScreenTui."""

    def __init__(
        self,
        ui: FullScreenTui,
        status: Callable[[], str],
        interrupt: Callable[[], None],
    ) -> None:
        self._ui = ui
        self._status = status
        self._interrupt = interrupt
        self._ticker: asyncio.Task[None] | None = None

    async def __aenter__(self) -> _FullScreenTurnView:
        self._ui._begin_turn(self._status, self._interrupt)
        self._ticker = asyncio.create_task(self._tick())
        return self

    async def _tick(self) -> None:
        while True:
            await asyncio.sleep(0.12)
            self._ui.invalidate()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._ticker is not None:
            self._ticker.cancel()
        self._ui._end_turn()
        if self._ticker is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._ticker
            self._ticker = None

    def write(self, text: str) -> None:
        self._ui.write(text)

    @contextlib.asynccontextmanager
    async def pause(self) -> AsyncIterator[None]:
        # Inline question/approval dialogs live inside the same Application.
        yield


class FullScreenTui:
    """Full-screen alternate-screen front end for :class:`karox6.tui.ChatApp`.

    Layout (top to bottom):
    1. Scrollable conversation pane (fills available height).
    2. The activity line: what the running turn does and for how long (blank between
       turns), queued messages and how far the view is scrolled up.
    3. The input box (multiline prompt, inline question/approval or hidden secret) with
       the keys worth knowing set into its lower edge; a floating ``CompletionsMenu`` and
       the ``Ctrl+R`` ``SearchToolbar``.
    4. The status bar (model, project/branch, context fill, cost, turn time, approvals).
    """

    def __init__(
        self,
        *,
        workspace: Path | None = None,
        home: Path | None = None,
        history: Path | History | None = None,
        color: bool = True,
        encoding: str | None = None,
        completer: Completer | None = None,
        complete_in_thread: bool = True,
        skills: bool = True,
        input: Input | None = None,
        output: Output | None = None,
        model: str = "",
        approval_mode: str = "ask",
        splash: Splash | None = None,
        theme: Theme | None = None,
        legacy_glyphs: bool = False,
        copy_to_clipboard: Callable[[str], str] | None = None,
    ) -> None:
        self._workspace = (workspace or Path.cwd()).resolve()
        self._color = color
        self._theme = theme if theme is not None else Theme("ansi", 4 if color else 0)
        self._glyph = _glyphs(encoding or getattr(sys.stdout, "encoding", None), legacy_glyphs)
        self._fallback_model = model
        self._fallback_approval = approval_mode
        self._fallback_branch = _git_branch(self._workspace)
        self._chat_app: ChatApp | None = None

        self._mode: str = "prompt"  # "prompt" | "running" | "question" | "secret" | "pick"
        self.dialogs = Dialogs(self)
        self._prompt_text: str = self._glyph["prompt"]
        self._more_text: str = self._glyph["more"]
        self._turn_active: bool = False
        self._jobs_ticker: asyncio.Future[None] | None = None  # see _jobs_changed
        self._turn_status_fn: Callable[[], str] | None = None
        self._turn_interrupt_fn: Callable[[], None] | None = None

        self._read_future: asyncio.Future[str] | None = None
        self._closed = False  # _stop ran: reads after it get EOF, never a dead future
        # Messages sent while a turn runs, each with the pictures attached to its draft.
        self._queued_inputs: deque[tuple[str, str, list[Path]] | BaseException] = deque()
        self._copy_fn = copy_to_clipboard
        self.draft = Draft(self)
        self._notice: tuple[str, float] | None = None  # (text, until) on the activity line
        self._notice_timer: asyncio.TimerHandle | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._copy_tasks: set[asyncio.Task[None]] = set()  # a selection copy in flight

        self._transcript = _TranscriptControl()
        self._transcript.on_copy = self._copy_selection

        resolved_home = home or (history.parent if isinstance(history, Path) else None)
        base_completer = completer or build_completer(
            workspace=self._workspace, home=resolved_home, skills=skills
        )
        active_completer: Completer = (
            ThreadedCompleter(base_completer) if complete_in_thread else base_completer
        )
        self._input_buffer = CompletionBuffer(
            name="karox_input",
            history=build_history(history),
            completer=active_completer,
            complete_while_typing=True,
            multiline=True,
            on_text_changed=self._typed,
        )
        self._typed_at = 0.0
        self._answer_buffer = Buffer(name="karox_answer", multiline=False)
        self._secret_buffer = Buffer(name="karox_secret", multiline=False)
        self._pick_buffer = Buffer(
            name="karox_pick", multiline=False, on_text_changed=self.dialogs.filter_changed
        )
        self._search_toolbar = SearchToolbar(ignore_case=True)

        self.layout = ScreenLayout(self)
        self.keys = KeyMap(self)

        depth = {0: ColorDepth.DEPTH_1_BIT, 4: ColorDepth.DEPTH_4_BIT, 8: ColorDepth.DEPTH_8_BIT}
        self._app: Application[None] = Application(
            layout=Layout(self.layout.build(), focused_element=self.layout.input_window),
            style=_build_style(color, self._theme),
            color_depth=depth.get(self._theme.depth, ColorDepth.DEPTH_24_BIT)
            if color
            else ColorDepth.DEPTH_1_BIT,
            key_bindings=self.keys.build(),
            full_screen=True,
            mouse_support=True,
            min_redraw_interval=0.02,
            terminal_size_polling_interval=0.2,
            input=input,
            output=output,
        )
        self._app.input = coalescing_input(self._app.input)
        self._app.ttimeoutlen = 0.12
        if splash is not None:
            self._adopt(splash)

        self._app_task: asyncio.Task[None] | None = None
        self._active: bool = False

    def _adopt(self, splash: Splash) -> None:
        """The start-up frame (karox6.splash) has already put the terminal into the
        alternate screen and painted what the first frame shows. Entering again would
        make some terminals save the cursor a second time (and put it back in the wrong
        place on exit), so the app's own "enter" only moves the cursor home; the first
        frame then redraws the same cells."""
        output = self._app.output
        enter = output.enter_alternate_screen

        def enter_once() -> None:
            if splash.take_over():
                output.cursor_goto(0, 0)
            else:
                enter()

        output.enter_alternate_screen = enter_once  # type: ignore[method-assign]

    # -- public properties & wiring ----------------------------------------------------

    @property
    def app(self) -> Application[None]:
        return self._app

    @property
    def transcript(self) -> _TranscriptControl:
        return self._transcript

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def input_buffer(self) -> Buffer:
        return self._input_buffer

    def attach_app(self, chat_app: ChatApp) -> None:
        self._chat_app = chat_app
        chat_app.paint.mark_frames = True  # the conversation pane copies without the frames
        chat_app.on_jobs = self._jobs_changed
        self.invalidate()

    def _jobs_changed(self) -> None:
        """Background work started or ended: keep the activity line's spinner and time
        moving while any runs (a turn has its own ticker)."""
        self.invalidate()
        if self._jobs_ticker is None and self._chat_app is not None and self._chat_app.jobs():
            self._jobs_ticker = asyncio.ensure_future(self._tick_jobs())

    async def _tick_jobs(self) -> None:
        try:
            while self._chat_app is not None and self._chat_app.jobs() and not self._closed:
                await asyncio.sleep(0.12)
                self.invalidate()
        finally:
            self._jobs_ticker = None
            self.invalidate()

    def columns(self) -> int:
        """Cells a line of the conversation can take (the scrollbar column left out)."""
        return max(self._app.output.get_size().columns - 1, 20)

    def prefill(self, text: str) -> None:
        """Put ``text`` into the input line, cursor at its end (an undone message comes
        back for editing); text the user has already typed is not replaced."""
        if not self._input_buffer.text:
            self._input_buffer.set_document(Document(text, len(text)), bypass_readonly=True)
            self.invalidate()

    def copy_to_clipboard(self, text: str) -> str:
        """How the selection and ``/copy`` copy: the injected writer, or the real
        system clipboard. This runs in a worker thread; an OSC 52 sequence is written
        to the terminal by the event loop, not from here."""
        if self._copy_fn is not None:
            return self._copy_fn(text)
        from karox6.clipboard import copy_text

        return copy_text(text, emit_osc52=self._emit_osc52)

    def _emit_osc52(self, seq: str) -> None:
        loop = self._loop
        if loop is None or loop is _running_loop():
            self._write_osc52(seq)
        else:
            with contextlib.suppress(RuntimeError):  # the loop closed: the app is gone
                loop.call_soon_threadsafe(self._write_osc52, seq)

    def _write_osc52(self, seq: str) -> None:
        self._app.output.write_raw(seq)
        self._app.output.flush()

    def invalidate(self) -> None:
        if self._app.is_running and not self._app.is_done:
            self._app.invalidate()

    def write(self, text: str) -> None:
        held = _command_output.get()
        if held is not None:
            held.append(text)
            return
        self._transcript.append(text)
        self.invalidate()

    def turn_display(
        self,
        write: Callable[[str], None],
        status: Callable[[], str],
        interrupt: Callable[[], None],
    ) -> _FullScreenTurnView:
        del write
        return _FullScreenTurnView(self, status, interrupt)

    # -- lifecycle & guaranteed terminal restore ---------------------------------------

    async def __aenter__(self) -> FullScreenTui:
        self._active = True
        self._loop = asyncio.get_running_loop()
        atexit.register(self._restore_terminal)
        try:
            self._app_task = asyncio.create_task(self._app.run_async(handle_sigint=False))
            self._app_task.add_done_callback(self._on_app_done)
            # Let the Application enter the alternate screen and draw the first frame.
            await asyncio.sleep(0)
            if self._app_task.done():
                await self._app_task
        except BaseException:
            await self._stop()
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._stop()

    async def _stop(self) -> None:
        self._closed = True  # a read arriving after this point gets EOF, not a dead future
        self.draft.enter_waiting = False
        if self._notice_timer is not None:
            self._notice_timer.cancel()
            self._notice_timer = None
        for pending in [*self.draft.paste_tasks, *self._copy_tasks, *self.draft.live_commands]:
            pending.cancel()  # the clipboard thread (a daemon) is left to finish alone
        self._fail_pending(EOFError())
        try:
            task = self._app_task
            self._app_task = None
            if self._app.is_running and not self._app.is_done:
                self._app.exit()
            elif task is not None and not task.done():
                task.cancel()
            if task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
                except (asyncio.CancelledError, TimeoutError, EOFError, Exception):
                    if not task.done():
                        task.cancel()
                        with contextlib.suppress(BaseException):
                            await task
        finally:
            self._restore_terminal()

    def _restore_terminal(self) -> None:
        if not self._active:
            return
        self._active = False
        with contextlib.suppress(Exception):
            atexit.unregister(self._restore_terminal)
        with contextlib.suppress(Exception):
            self._app.renderer.reset(leave_alternate_screen=True)

    def _on_app_done(self, task: asyncio.Task[None]) -> None:
        exc: BaseException = EOFError()
        if not task.cancelled():
            err = task.exception()
            if err is not None:
                exc = err
        self._fail_pending(exc)

    def _fail_pending(self, exc: BaseException) -> None:
        for fut in (self._read_future, self.dialogs.question, self.dialogs.pick_future):
            if fut is not None and not fut.done():
                fut.set_exception(exc)

    # -- ChatApp I/O callables ---------------------------------------------------------

    async def read_line(self, prompt: str) -> str:
        if self._closed:
            raise EOFError
        self._prompt_text = prompt
        self._set_mode("prompt")
        if self._queued_inputs:
            item = self._queued_inputs.popleft()
            if isinstance(item, BaseException):
                raise item
            text, shown, images = item
            if self._chat_app is not None:
                self._chat_app.images.take_for_next(images)
            self.draft.echo(shown)
            return text
        if self._app_task is not None and self._app_task.done():
            raise EOFError
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._read_future = fut
        try:
            return await fut
        finally:
            if self._read_future is fut:
                self._read_future = None

    def _typed(self, _buffer: Buffer) -> None:
        self._typed_at = time.monotonic()

    # -- turn & mode transitions -------------------------------------------------------

    def _begin_turn(self, status: Callable[[], str], interrupt: Callable[[], None]) -> None:
        self._turn_active = True
        self._turn_status_fn = status
        self._turn_interrupt_fn = interrupt
        if self._mode not in ("question", "secret", "pick"):
            self._set_mode("running")
        else:
            self.invalidate()

    def _end_turn(self) -> None:
        self._turn_active = False
        self._turn_status_fn = None
        self._turn_interrupt_fn = None
        if self._mode == "running":
            self._set_mode("prompt")
        else:
            self.invalidate()

    def _set_mode(self, mode: str) -> None:
        self._mode = mode
        target = {
            "prompt": self.layout.input_window,
            "question": self.layout.answer_window,
            "secret": self.layout.secret_window,
            "pick": self.layout.pick_window,
            "running": self.layout.input_window,
        }[mode]
        with contextlib.suppress(ValueError):
            self._app.layout.focus(target)
        self.invalidate()

    # -- rendering helpers -------------------------------------------------------------

    def write_block(self, folded: str, full: str) -> None:
        """Lines that Ctrl+O switches between their short and their full form."""
        self._transcript.append_block(folded, full)
        self.invalidate()

    def set_live(self, text: str) -> None:
        """The line of the answer still being streamed (replaced as it grows)."""
        self._transcript.set_live(text)
        self.invalidate()

    def _set_notice(self, text: str, seconds: float = 3.0) -> None:
        """A short message on the right of the activity line ("copied 42 chars")."""
        if self._closed:
            return
        self._notice = (text, time.monotonic() + seconds)
        if self._notice_timer is not None:
            self._notice_timer.cancel()
        with contextlib.suppress(RuntimeError):  # a loop might not be running in a test
            self._notice_timer = asyncio.get_running_loop().call_later(
                seconds + 0.05, self.invalidate
            )
        self.invalidate()

    def _copy_selection(self, text: str) -> None:
        """Drag released with text under it: put it on the clipboard off the event
        loop (a Windows clipboard call can block on another app's window)."""
        from karox6.clipboard import in_daemon_thread

        async def go() -> None:
            try:
                how = await in_daemon_thread(self.copy_to_clipboard, text)
            except Exception as exc:
                self._set_notice(f"copy failed: {exc}", 4.0)
            else:
                via = " via OSC 52" if how == "osc52" else ""
                self._set_notice(f"copied {len(text)} chars{via}")

        task = asyncio.ensure_future(go())
        self._copy_tasks.add(task)
        task.add_done_callback(self._copy_tasks.discard)

    # -- the draft and what is pasted into it -------------------------------------------

    # -- key bindings ------------------------------------------------------------------
