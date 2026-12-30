"""The completion buffer's deletion retry and cancellation behaviour."""

import asyncio
import threading
from collections.abc import Callable, Iterator

import pytest
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, ThreadedCompleter
from prompt_toolkit.document import Document

from karox6.tui_completion import CompletionBuffer


class SlowCompleter(Completer):
    """A completer whose thread can be held open while more input arrives."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.entered = threading.Event()
        self.release = threading.Event()

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterator[Completion]:
        del complete_event
        self.calls.append(document.text)
        self.entered.set()
        self.release.wait(2)
        yield Completion("completion", start_position=0)


async def wait_for(predicate: Callable[[], bool], timeout: float = 1.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


def buffer_for(completer: SlowCompleter, text: str, cursor: int) -> CompletionBuffer:
    return CompletionBuffer(
        completer=ThreadedCompleter(completer),
        complete_while_typing=True,
        document=Document(text, cursor),
    )


@pytest.mark.parametrize(
    ("cursor", "forward", "remaining"),
    [(2, False, "a"), (0, True, "b")],
    ids=["backspace", "delete"],
)
def test_completion_after_delete_retries_a_running_threaded_completion(
    cursor: int, forward: bool, remaining: str
) -> None:
    async def scenario() -> None:
        completer = SlowCompleter()
        buf = buffer_for(completer, "ab", cursor)
        first = asyncio.create_task(buf._async_completer())
        try:
            await wait_for(completer.entered.is_set)
            deleted = buf.delete() if forward else buf.delete_before_cursor()
            assert deleted
            completer.release.set()
            await asyncio.wait_for(first, 1)

            assert completer.calls == ["ab", remaining]
            assert buf.complete_state is not None
            assert buf.complete_state.completions
        finally:
            completer.release.set()
            if not first.done():
                first.cancel()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", ["cancel_completion", "reset"])
def test_cancelling_completion_drops_a_retry_queued_by_delete(cancel: str) -> None:
    async def scenario() -> None:
        completer = SlowCompleter()
        buf = buffer_for(completer, "ab", 2)
        first = asyncio.create_task(buf._async_completer())
        try:
            await wait_for(completer.entered.is_set)
            assert buf.delete_before_cursor()
            if cancel == "reset":
                buf.reset()
            else:
                buf.cancel_completion()
            completer.release.set()
            await asyncio.wait_for(first, 1)

            assert completer.calls == ["ab"]
            assert buf.complete_state is None
        finally:
            completer.release.set()
            if not first.done():
                first.cancel()

    asyncio.run(scenario())


def test_a_click_on_a_closed_popup_does_nothing():
    CompletionBuffer().go_to_completion(0)
