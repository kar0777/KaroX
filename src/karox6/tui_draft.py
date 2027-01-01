"""The message being written: pastes, pictures from the clipboard, sending it."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any

from prompt_toolkit.document import Document
from prompt_toolkit.key_binding import KeyPressEvent

from karox6.chat_input import pasted_line_end
from karox6.tui import ChatApp
from karox6.tui_paste import WARN_BYTES, PasteChunks
from karox6.tui_text import plain_text

if TYPE_CHECKING:
    from karox6.tui_app import FullScreenTui


# What a command writes while a turn runs, held until it is done: its lines then stay
# together however the turn streams beside it.
command_output: ContextVar[list[str] | None] = ContextVar("karox_command_output", default=None)


class Draft:
    def __init__(self, ui: FullScreenTui) -> None:
        self.ui = ui
        self.pastes = PasteChunks()
        self._large_ok: str | None = None  # the draft whose size the user confirmed
        # Clipboard reads (Ctrl+V, Alt+V) run one after another, each for the draft that
        # was being typed when its key was pressed and at the cursor position then.
        self._number = 0  # changes when a draft ends: what is still on its way is dropped
        self.paste_tasks: list[asyncio.Future[None]] = []
        self._paste_slot: int | None = None  # where the next clipboard text lands
        self.enter_waiting = False  # an Enter waiting for the clipboard reads to end
        self._cr_at: tuple[int, float] | None = None  # a paste ended in CR: (cursor, time)
        self.live_commands: set[asyncio.Task[None]] = set()  # answered beside a turn

    def end(self) -> None:
        """The draft is over (sent, or cancelled with Ctrl+C): the pastes behind its
        placeholders go, and a clipboard read still on its way is dropped, so that
        neither lands in the next draft."""
        self._number += 1
        self.pastes.clear()
        self._large_ok = None
        self._cr_at = None
        self.enter_waiting = False
        self._paste_slot = None
        for task in self.paste_tasks:
            task.cancel()
        self.paste_tasks.clear()

    def _queue_clipboard(self, job: Callable[[int], Coroutine[Any, Any, None]]) -> None:
        """Run ``job`` (it gets the draft it was asked for) after the clipboard reads
        asked before it: two quick Ctrl+V both land, in order."""
        ui = self.ui
        if ui._chat_app is None or ui._closed:
            return
        if not self.paste_tasks:
            self._paste_slot = ui._input_buffer.cursor_position
        previous = self.paste_tasks[-1] if self.paste_tasks else None
        draft = self._number

        async def run() -> None:
            if previous is not None:
                await asyncio.wait([previous])
            if draft == self._number:
                await job(draft)

        task = asyncio.ensure_future(run())
        self.paste_tasks.append(task)
        task.add_done_callback(self._paste_done)

    def _paste_done(self, task: asyncio.Future[None]) -> None:
        if task in self.paste_tasks:
            self.paste_tasks.remove(task)
        if not task.cancelled() and task.exception() is not None:
            self.ui.write(f"  cannot read the clipboard: {task.exception()}\n")
        if not self.paste_tasks:
            self._paste_slot = None
            if self.enter_waiting and not self.ui._closed:
                self.enter_waiting = False
                self.submit(None)

    def paste_from_clipboard(self) -> None:
        """Ctrl+V, or a bracketed paste that arrived empty: text goes into the input
        like any paste; a picture attaches to the next message. The Windows Terminal
        sends nothing for an image-only clipboard, so the empty case looks there."""
        self._queue_clipboard(self._clipboard_text_or_image)

    def attach_clipboard_image(self) -> None:
        async def job(_draft: int) -> None:
            await self.ui._chat_app.images.paste()  # type: ignore[union-attr]

        self._queue_clipboard(job)

    async def _clipboard_text_or_image(self, draft: int) -> None:
        from karox6.clipboard import grab_text, in_daemon_thread

        text = await in_daemon_thread(grab_text)
        if draft != self._number:
            return
        if text:
            self._insert_clipboard_text(text.replace("\r\n", "\n").replace("\r", "\n"))
            return
        chat = self.ui._chat_app
        assert chat is not None
        await chat.images.paste()

    def _insert_clipboard_text(self, text: str) -> None:
        """Where the Ctrl+V was pressed, whatever was typed after it: the text lands
        there, behind earlier pastes of the same chain."""
        buf = self.ui._input_buffer
        shown = self.pastes.offer(text)
        value, cursor = buf.text, buf.cursor_position
        at = min(self._paste_slot if self._paste_slot is not None else cursor, len(value))
        if at == cursor:
            buf.insert_text(shown)
        else:
            buf.save_to_undo_stack()
            after = cursor + len(shown) if cursor >= at else cursor
            buf.set_document(Document(value[:at] + shown + value[at:], after), bypass_readonly=True)
        self._paste_slot = at + len(shown)
        self.ui.invalidate()

    def insert_paste(self, raw: str) -> None:
        """A bracketed paste, at once and at the cursor, so what is typed around it
        stays in order. A CR LF pair cut between two pastes is still one line end."""
        buf = self.ui._input_buffer
        now = time.monotonic()
        if raw.startswith("\n") and self._cr_at is not None:
            at, when = self._cr_at
            if at == buf.cursor_position and now - when < 0.5:
                raw = raw[1:]
        if raw:
            buf.insert_text(self.pastes.offer(raw.replace("\r\n", "\n").replace("\r", "\n")))
            self.ui.invalidate()
        self._cr_at = (buf.cursor_position, now) if raw.endswith("\r") else None

    def submit(self, event: KeyPressEvent | None) -> None:
        """Enter: a line end inside a paste, a completion, or the message itself. The
        ``event`` is None when the Enter was waiting for a clipboard read."""
        ui = self.ui
        buf = ui._input_buffer
        if self._edit_on_enter(event):
            return
        shown = buf.text
        text = self.pastes.expand(shown)  # placeholders become their payloads
        size = len(text.encode("utf-8"))
        if size > WARN_BYTES and shown != self._large_ok:
            self._large_ok = shown
            ui.write(
                f"  ! this message is {size / (1024 * 1024):.1f} MB — "
                "a model sees every byte. Enter again sends it.\n"
            )
            return
        if text != shown:
            buf.set_document(Document(text, len(text)), bypass_readonly=True)
        if text.strip():
            buf.append_to_history()
        buf.cancel_completion()
        buf.reset()
        self.end()
        self._send_or_queue(text, shown)

    def _edit_on_enter(self, event: KeyPressEvent | None) -> bool:
        """Whether Enter edited the draft instead of submitting it."""
        buf = self.ui._input_buffer
        doc = buf.document
        if doc.text_before_cursor.endswith("\\") and not doc.text_after_cursor:
            buf.delete_before_cursor(1)
            buf.insert_text("\n")
            return True
        if event is not None and pasted_line_end(event):
            buf.insert_text("\n")
            return True
        state = buf.complete_state
        if state is not None and state.current_completion is not None:
            buf.apply_completion(state.current_completion)
            return True
        return False

    def _send_or_queue(self, text: str, shown: str) -> None:
        ui = self.ui
        chat = ui._chat_app
        if ui._turn_active and chat is not None and chat.commands.runs_now(text):
            self._run_beside_turn(chat, text.strip())
            return
        # The draft's pictures go with this line, not with whichever is read next (a
        # second Enter can come before the chat loop has taken the first line).
        images: list[Path] = []
        if ui._chat_app is not None and (ui._read_future is not None or text.strip()):
            images = list(ui._chat_app.images.pending)
            ui._chat_app.images.pending.clear()
        if ui._read_future is not None and not ui._read_future.done():
            self.echo(shown)
            if ui._chat_app is not None:
                ui._chat_app.images.take_for_next(images)
            ui._read_future.set_result(text)
        elif text.strip():
            ui._queued_inputs.append((text, shown, images))
            ui.invalidate()  # the status bar counts what is waiting

    def wake(self, text: str) -> None:
        """Send ``text`` for KaroX itself; what the user is typing stays as it is."""
        ui = self.ui
        if ui._read_future is not None and not ui._read_future.done():
            self.echo(text)
            ui._read_future.set_result(text)
        else:
            ui._queued_inputs.append((text, text, []))

    def _run_beside_turn(self, chat: ChatApp, line: str) -> None:
        """Answer a command that only looks or sets something, without waiting for the
        turn to end. It runs in a task, so in a context, of its own."""

        async def go() -> None:
            held: list[str] = []
            command_output.set(held)
            try:
                await chat.commands.run(line)
            except Exception as exc:  # said in the chat, never lost in a task
                held.append(f"{line}: {plain_text(str(exc))}\n")
            finally:
                command_output.set(None)
            if not self.ui._closed:
                self.echo(line)
                self.ui.write("".join(held) + "\n")

        task = asyncio.ensure_future(go())
        self.live_commands.add(task)
        task.add_done_callback(self.live_commands.discard)

    def echo(self, text: str) -> None:
        ui = self.ui
        if not text:
            return
        lines = text.split("\n")
        prefix = ui._prompt_text
        more = ui._more_text
        paint = ui._chat_app.paint if ui._chat_app is not None else None
        if ui._color and paint is not None:
            # On a band of its own (dark and light themes): your messages are easy to find
            # among the answers and tool lines when scrolling back. "Erase to the end of
            # the line" paints the rest of the row in the band's colour.
            band = "+user_bg" if paint.theme.sgr("user_bg") else ""
            fill = "\x1b[K" if band else ""
            rendered = [
                paint(f"accent+bold{band}", prefix)
                + paint(f"user{band}", plain_text(lines[0]) + fill)
            ]
            rendered.extend(
                paint(f"muted{band}", more) + paint(f"user{band}", plain_text(line) + fill)
                for line in lines[1:]
            )
        else:
            rendered = [f"{prefix}{plain_text(lines[0])}"]
            rendered.extend(f"{more}{plain_text(line)}" for line in lines[1:])
        ui._transcript.scroll.to_bottom()
        # A blank line before and after: the agent's answer starts apart from the question.
        ui.write("\n" + "\n".join(rendered) + "\n\n")
