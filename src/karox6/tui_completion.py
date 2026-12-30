"""Completion behaviour shared by the terminal input buffers."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any, cast, override

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.auto_suggest import DynamicAutoSuggest
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import DynamicCompleter, ThreadedCompleter
from prompt_toolkit.document import Document
from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.filters import Condition, is_true
from prompt_toolkit.shortcuts import CompleteStyle, PromptSession
from prompt_toolkit.utils import to_str
from prompt_toolkit.validation import DynamicValidator


class CompletionBuffer(Buffer):
    """A prompt buffer whose popup also refreshes when text is deleted.

    prompt_toolkit starts ``complete_while_typing`` completion from ``insert_text``
    only. Its retry logic then treats growth as continued typing, but a shrinking
    document as a reason to stop. One Backspace therefore closes the popup instead
    of widening the filter again. Deletions start completion here too; when a slow
    completer is still busy, one restart is queued so a burst of Backspaces completes
    for the final text rather than being lost in the already-running task.
    """

    @override
    def go_to_completion(self, index: int | None) -> None:
        # A click on the popup may arrive after the popup has closed.
        if self.complete_state is not None:
            super().go_to_completion(index)

    @override
    def _create_completer_coroutine(self) -> Callable[..., Coroutine[Any, Any, None]]:
        inner = super()._create_completer_coroutine()
        self._completion_running = False
        self._retry_completion_after_delete = False

        async def complete(*args: Any, **kwargs: Any) -> None:
            if self._completion_running:
                return
            self._completion_running = True
            try:
                await inner(*args, **kwargs)
                while self._retry_completion_after_delete:
                    self._retry_completion_after_delete = False
                    # A restart caused by deletion is ordinary typing completion, not a
                    # replay of whatever manual selection options the first call had.
                    await inner()
            finally:
                self._completion_running = False

        return complete

    @property
    def completion_running(self) -> bool:
        return self._completion_running

    @override
    def cancel_completion(self) -> None:
        self._retry_completion_after_delete = False
        super().cancel_completion()

    @override
    def reset(self, document: Document | None = None, append_to_history: bool = False) -> None:
        self._retry_completion_after_delete = False
        super().reset(document=document, append_to_history=append_to_history)

    def _complete_after_delete(self, deleted: str) -> None:
        if not deleted or not self.completer or not self.complete_while_typing():
            return
        if self._completion_running:
            self._retry_completion_after_delete = True
        else:
            get_app().create_background_task(self._async_completer())

    @override
    def delete_before_cursor(self, count: int = 1) -> str:
        deleted = super().delete_before_cursor(count)
        self._complete_after_delete(deleted)
        return deleted

    @override
    def delete(self, count: int = 1) -> str:
        deleted = super().delete(count)
        self._complete_after_delete(deleted)
        return deleted


class CompletionPromptSession(PromptSession[str]):
    """``PromptSession`` whose default buffer is a :class:`CompletionBuffer`.

    ``PromptSession`` hard-codes ``Buffer`` in its factory, so this mirrors that small
    factory with only the buffer class changed; the dynamic settings stay exactly the
    session's own, as upstream builds them.
    """

    @override
    def _create_default_buffer(self) -> Buffer:
        def accept(buff: Buffer) -> bool:
            cast(Application[str], get_app()).exit(
                result=buff.document.text, style="class:accepted"
            )
            return True

        return CompletionBuffer(
            name=DEFAULT_BUFFER,
            complete_while_typing=Condition(
                lambda: (
                    is_true(self.complete_while_typing)
                    and not is_true(self.enable_history_search)
                    and self.complete_style != CompleteStyle.READLINE_LIKE
                )
            ),
            validate_while_typing=self._dyncond("validate_while_typing"),
            enable_history_search=self._dyncond("enable_history_search"),
            validator=DynamicValidator(lambda: self.validator),
            completer=DynamicCompleter(
                lambda: (
                    ThreadedCompleter(self.completer)
                    if self.complete_in_thread and self.completer
                    else self.completer
                )
            ),
            history=self.history,
            auto_suggest=DynamicAutoSuggest(lambda: self.auto_suggest),
            accept_handler=accept,
            tempfile_suffix=lambda: to_str(self.tempfile_suffix or ""),
            tempfile=lambda: to_str(self.tempfile or ""),
        )
