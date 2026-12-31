"""What runs in the chat now: the turn, and slow work beside it."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import TYPE_CHECKING, Any, Protocol

from karox6.chat_jobs import Job
from karox6.core import events as ev
from karox6.core.digest import brief
from karox6.tui_text import _plain_text

if TYPE_CHECKING:
    from types import TracebackType

    from karox6.tui import ChatApp


class TurnView(Protocol):
    """Live turn presentation used by Work.run_turn."""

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


class Work:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self.display: TurnView | None = None
        self.started = 0.0
        self.phase = ""
        self.active_tools: dict[str, ev.ToolStarted] = {}
        self.turn_running = False
        self._jobs: list[Job] = []
        self.tasks: set[asyncio.Task[None]] = set()
        self._said_running = ""
        self._held: list[str] = []  # what background work said during a turn
        self.on_jobs: Callable[[], None] | None = None  # the full-screen UI: redraw while busy

    async def run_turn(self, action: Callable[[], Awaitable[str]], phase: str) -> str:
        chat = self.chat
        self.started = time.monotonic()
        self.phase = phase
        self.active_tools.clear()
        chat.view.had_tools = False
        chat.view.streamed_text = False
        ready = asyncio.Event()

        async def consume() -> str:
            await ready.wait()
            return await action()

        worker = asyncio.create_task(consume())

        def interrupt() -> None:
            # Repeated keys during cleanup must not cancel the cleanup itself.
            if not worker.done() and not worker.cancelling():
                self.phase = "Stopping"
                self.active_tools.clear()
                worker.cancel()

        write = chat.write
        restore = _trap_sigint(interrupt)
        self.turn_running = True
        try:
            display = (
                chat._display_factory(write, self._progress, interrupt)
                if chat._display_factory
                else None
            )
            async with display if display is not None else contextlib.nullcontext():
                if display is None:
                    chat.write(f"  {self.phase}...\n")
                else:
                    self.display = display
                    chat.write = display.write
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
                    chat.view.end_stream()
                    chat.write(chat.paint("warning", f"{chat.glyph['warn']} stopped") + "\n")
                    return "cancelled"
        finally:
            self.turn_running = False
            self.display = None
            chat.write = write
            try:
                if not worker.done():
                    interrupt()
                    with contextlib.suppress(asyncio.CancelledError):
                        await worker
            finally:
                restore()
                held, self._held = self._held, []
                for text in held:  # background work that finished during the turn
                    chat.write(text)
                self._say_running()

    def _say_running(self) -> None:
        """What the turns left running (a dev server), said when it changed."""
        chat = self.chat
        session = getattr(chat, "session", None)
        note = session.jobs.running_note() if session is not None else ""
        if note and note != self._said_running:
            chat.write(
                chat.paint("dim", f"still running in the background: {_plain_text(note)}") + "\n"
            )
        self._said_running = note

    def jobs(self) -> list[tuple[str, float]]:
        """(what, seconds) of the slow work running now, oldest first."""
        now = time.monotonic()
        return [(job.phase or job.label, now - job.started) for job in self._jobs]

    @contextlib.contextmanager
    def busy(self, label: str) -> Iterator[Job]:
        """Show ``label`` on the activity line while the block runs."""
        job = Job(label, time.monotonic())
        if self.on_jobs is None:  # no activity line (plain or inline mode): one line
            self.chat.write(self.chat.paint("dim", f"{label}...") + "\n")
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
        if self.turn_running:
            self._held.append(text)
        else:
            self.chat.write(text)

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
                        self.chat.paint(
                            "red", f"{self.chat.glyph['fail']} {label}: {_plain_text(str(exc))}"
                        )
                        + "\n"
                    )

        task = asyncio.ensure_future(run())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def activity(self) -> tuple[str, float]:
        """What the running turn is doing now, and for how long it has run."""
        elapsed = time.monotonic() - self.started
        phase = self.phase
        if self.active_tools:
            calls = list(self.active_tools.values())
            names = (" ".join(_plain_text(call.name).split())[:80] for call in calls)
            phase = "Running " + ", ".join(dict.fromkeys(names))
            if len(calls) == 1:
                target = _plain_text(brief(calls[0].arguments, 60))
                phase += f" {target}" if target else ""
        return phase, elapsed

    def _progress(self) -> str:
        phase, elapsed = self.activity()
        spin = self.chat.glyph.get("spin", "|/-\\")
        spinner = spin[int(elapsed * 10) % len(spin)]
        return f"{spinner} {elapsed:.1f}s  {phase}"
