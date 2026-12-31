"""What every key does, by what the screen shows (prompt, running turn, question, list)."""

from __future__ import annotations

import sys
from collections import deque
from collections.abc import Callable
from typing import TYPE_CHECKING

from prompt_toolkit.filters import Condition, has_completions, is_searching
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.keys import Keys

from karox6.chat_input import PromptInterrupt
from karox6.tui_picker import ROWS as PICK_ROWS
from karox6.tui_text import (
    _plain_text,
)

if TYPE_CHECKING:
    from karox6.tui_app import FullScreenTui


def _windows_terminal() -> bool:
    return sys.platform == "win32"


class KeyMap:
    def __init__(self, ui: FullScreenTui) -> None:
        self.ui = ui

    def in_mode(self, *modes: str) -> Condition:
        return Condition(lambda: self.ui._mode in modes)

    def _add_scroll_keys(self, keys: KeyBindings) -> None:
        """The conversation scrolls in every mode."""

        def _end_should_scroll() -> bool:
            if self.ui._transcript.follow:
                return False
            if self.ui._mode == "running" and not self.ui._input_buffer.text:
                return True
            buf = self.ui._app.current_buffer
            return not buf.text or buf.document.is_cursor_at_the_end_of_line

        @keys.add("pageup", eager=True)
        def _page_up(event: KeyPressEvent) -> None:
            if self.ui._transcript.scroll_page_up():
                event.app.invalidate()

        @keys.add("pagedown", eager=True)
        def _page_down(event: KeyPressEvent) -> None:
            if self.ui._transcript.scroll_page_down():
                event.app.invalidate()

        @keys.add("end", filter=Condition(_end_should_scroll) & ~is_searching)
        @keys.add("c-end", eager=True)
        def _to_bottom(event: KeyPressEvent) -> None:
            if self.ui._transcript.scroll_to_bottom():
                event.app.invalidate()

        @keys.add("c-home", eager=True)
        def _ctrl_home(event: KeyPressEvent) -> None:
            if self.ui._transcript.scroll_to_top():
                event.app.invalidate()

        @keys.add("c-o", eager=True)
        def _toggle_output(event: KeyPressEvent) -> None:
            self.ui._transcript.toggle_blocks()
            event.app.invalidate()

    def _alt_key(self, event: KeyPressEvent) -> bool:
        """Alt+Enter and Alt+V arrive as Escape plus the key in one read. Where Escape
        is eager (a stop must not wait for a possible second key) a two-key binding
        would never see its second key, so the pair is recognised here."""
        pending = event.key_processor.input_queue
        if not pending or is_searching():
            return False
        if pending[0].key in (Keys.ControlM, Keys.ControlJ):
            self.ui._input_buffer.insert_text("\n")
        elif pending[0].key == "v":
            self.ui.draft.attach_clipboard_image()
        else:
            return False
        pending.popleft()
        return True

    def _add_turn_keys(self, keys: KeyBindings) -> None:
        """Stopping the turn that runs."""
        in_running = self.in_mode("running")

        @keys.add("c-c", eager=True, filter=in_running)
        @keys.add("<sigint>", eager=True, filter=in_running)
        def _stop_turn(event: KeyPressEvent) -> None:
            self.ui._queued_inputs.clear()
            if self.ui._turn_interrupt_fn is not None:
                self.ui._turn_interrupt_fn()
            event.app.invalidate()

        @keys.add("escape", eager=True, filter=in_running)
        def _escape_running(event: KeyPressEvent) -> None:
            if self._alt_key(event):
                return
            if self.ui._input_buffer.complete_state is not None:
                self.ui._input_buffer.cancel_completion()  # closes the menu, not the turn
            else:
                _stop_turn(event)

    def _add_dialog_keys(self, keys: KeyBindings) -> None:
        """A question, or a secret typed unseen."""
        in_question = self.in_mode("question")
        in_secret = self.in_mode("secret")
        in_modal = in_question | in_secret

        @keys.add("enter", filter=in_question)
        def _submit_question(event: KeyPressEvent) -> None:
            del event
            text = self.ui._answer_buffer.text
            self.ui._answer_buffer.reset()
            self.ui._transcript.scroll_to_bottom()
            self.ui.write(f"  {_plain_text(self.ui.dialogs.question_prompt)}{_plain_text(text)}\n")
            if self.ui.dialogs.question is not None and not self.ui.dialogs.question.done():
                self.ui.dialogs.question.set_result(text)

        @keys.add("enter", filter=in_secret)
        def _submit_secret(event: KeyPressEvent) -> None:
            del event
            text = self.ui._secret_buffer.text
            self.ui._secret_buffer.reset()
            if self.ui.dialogs.question is not None and not self.ui.dialogs.question.done():
                self.ui.dialogs.question.set_result(text)

        @keys.add("escape", eager=True, filter=in_modal)
        @keys.add("c-c", eager=True, filter=in_modal)
        @keys.add("<sigint>", eager=True, filter=in_modal)
        def _cancel_modal(event: KeyPressEvent) -> None:
            del event
            self.ui._answer_buffer.reset()
            self.ui._secret_buffer.reset()
            if self.ui.dialogs.question is not None and not self.ui.dialogs.question.done():
                self.ui.dialogs.question.set_exception(KeyboardInterrupt())

        @keys.add(
            "c-d",
            filter=in_modal & Condition(lambda: not self.ui._app.current_buffer.text),
        )
        def _eof_modal(event: KeyPressEvent) -> None:
            del event
            if self.ui.dialogs.question is not None and not self.ui.dialogs.question.done():
                self.ui.dialogs.question.set_exception(EOFError())

    def _add_picker_keys(self, keys: KeyBindings) -> None:
        """The list picker."""
        in_pick = self.in_mode("pick")

        def _move(delta: int) -> Callable[[KeyPressEvent], None]:
            def handler(event: KeyPressEvent) -> None:
                del event
                if self.ui.dialogs.picking is not None:
                    self.ui.dialogs.picking.move(delta)
                    self.ui.invalidate()

            return handler

        # eager, like the transcript's PageUp/PageDown: while picking, these move the list.
        for name, delta in (
            ("up", -1),
            ("c-p", -1),
            ("s-tab", -1),
            ("down", 1),
            ("c-n", 1),
            ("tab", 1),
            ("pageup", -PICK_ROWS),
            ("pagedown", PICK_ROWS),
        ):
            keys.add(name, eager=True, filter=in_pick)(_move(delta))

        @keys.add("enter", filter=in_pick)
        def _pick_enter(event: KeyPressEvent) -> None:
            del event
            if self.ui.dialogs.picking is not None:
                choice = self.ui.dialogs.picking.chosen()
                if choice is not None:
                    self.ui.dialogs.pick_done(choice)

        @keys.add("escape", eager=True, filter=in_pick)
        @keys.add("c-c", eager=True, filter=in_pick)
        @keys.add("<sigint>", eager=True, filter=in_pick)
        def _pick_cancel(event: KeyPressEvent) -> None:
            del event
            self.ui.dialogs.pick_done(None)

    def _add_prompt_keys(self, keys: KeyBindings) -> None:
        """The waiting prompt: exit, the queue, completions, a second line."""
        in_prompt = self.in_mode("prompt")
        completing = has_completions | Condition(lambda: self.ui._input_buffer.completion_running)

        @keys.add("c-c", eager=True, filter=in_prompt)
        @keys.add("<sigint>", eager=True, filter=in_prompt)
        def _interrupt_prompt(event: KeyPressEvent) -> None:
            if is_searching():
                self.ui._search_toolbar.control.buffer.reset()
                event.app.layout.focus(self.ui.layout.input_window)
                return
            buf = self.ui._input_buffer
            empty = not buf.text
            buf.cancel_completion()
            buf.reset()
            self.ui.draft.end()
            if self.ui._chat_app is not None:
                self.ui._chat_app.images.pending.clear()  # their chips sat in the cleared box
            exc = PromptInterrupt(empty=empty)
            if self.ui._read_future is not None and not self.ui._read_future.done():
                self.ui._read_future.set_exception(exc)
            else:
                self.ui._queued_inputs.append(exc)

        @keys.add(
            "c-d",
            filter=in_prompt & ~is_searching & Condition(lambda: not self.ui._input_buffer.text),
        )
        def _eof_prompt(event: KeyPressEvent) -> None:
            del event
            exc = EOFError()
            if self.ui._read_future is not None and not self.ui._read_future.done():
                self.ui._read_future.set_exception(exc)
            else:
                self.ui._queued_inputs.append(exc)

        def _queued() -> bool:
            return any(isinstance(item, tuple) for item in self.ui._queued_inputs)

        @keys.add(
            "escape",
            eager=True,  # the command may end any moment: no wait for a second key
            filter=in_prompt & Condition(_queued) & ~completing,
        )
        def _clear_queue(event: KeyPressEvent) -> None:
            if self._alt_key(event):
                return
            # Messages typed while a command waits (a model list, the bridge): Esc
            # takes them back, as it does during a turn.
            self.ui._queued_inputs = deque(
                item for item in self.ui._queued_inputs if not isinstance(item, tuple)
            )
            self.ui.invalidate()

        @keys.add("escape", filter=in_prompt & completing)
        def _cancel_completion(event: KeyPressEvent) -> None:
            del event
            self.ui._input_buffer.cancel_completion()

        @keys.add("escape", "enter", filter=in_prompt & ~is_searching)  # running: see above
        def _alt_enter(event: KeyPressEvent) -> None:
            del event
            self.ui._input_buffer.insert_text("\n")

        @keys.add("escape", "v", filter=in_prompt & ~is_searching)
        def _alt_v(event: KeyPressEvent) -> None:
            del event
            self.ui.draft.attach_clipboard_image()  # reading the clipboard must not block typing

    def _add_edit_keys(self, keys: KeyBindings) -> None:
        """Writing, which a running turn does not stop."""
        writing = self.in_mode("prompt", "running") & ~is_searching

        @keys.add(Keys.BracketedPaste, filter=writing)
        def _bracketed_paste(event: KeyPressEvent) -> None:
            if not event.data:
                # The Windows Terminal sends an empty bracketed paste when the clipboard
                # holds a picture only: Ctrl+V then means "attach it". Another terminal's
                # empty paste is just empty (and must not read a clipboard behind its
                # back, say the one of a remote session's display).
                if _windows_terminal():
                    self.ui.draft.paste_from_clipboard()
                return
            self.ui.draft.insert_paste(event.data)

        @keys.add("c-v", filter=writing)
        def _ctrl_v(event: KeyPressEvent) -> None:
            del event
            self.ui.draft.paste_from_clipboard()

        @keys.add("c-j", filter=writing)
        def _ctrl_j(event: KeyPressEvent) -> None:
            del event
            self.ui._input_buffer.insert_text("\n")

        @keys.add("tab", filter=writing)
        def _tab(event: KeyPressEvent) -> None:
            del event
            buf = self.ui._input_buffer
            if buf.complete_state:
                buf.complete_next()
            else:
                buf.start_completion(select_first=True)

        @keys.add("s-tab", filter=writing)
        def _shift_tab(event: KeyPressEvent) -> None:
            del event
            buf = self.ui._input_buffer
            if buf.complete_state:
                buf.complete_previous()

        @keys.add("enter", filter=writing)
        def _enter(event: KeyPressEvent) -> None:
            if self.ui.draft.paste_tasks:
                # A clipboard read is still running: the message goes out once its
                # text (or picture) is in, not without it.
                self.ui.draft.enter_waiting = True
                return
            self.ui.draft.submit(event)

    def build(self) -> KeyBindings:
        """The keys of every mode. Of two that match, the one added last wins."""
        keys = KeyBindings()
        self._add_scroll_keys(keys)
        self._add_turn_keys(keys)
        self._add_dialog_keys(keys)
        self._add_picker_keys(keys)
        self._add_prompt_keys(keys)
        self._add_edit_keys(keys)
        return keys
