"""Reading from and writing to the terminal for the inline chat.

prompt_toolkit edits the line and keeps the history; without it, or with piped input,
plain ``input()`` does."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from karox6.chat_completer import build_completer
from karox6.tui_text import (
    _glyphs,
    _plain_text,
)

if TYPE_CHECKING:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import History
    from prompt_toolkit.input import Input
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.output import Output


ReadLine = Callable[[str], Awaitable[str]]  # raises EOFError at end of input

CLEAR_SCREEN = "\x1b[2J\x1b[H"


class PromptInterrupt(KeyboardInterrupt):
    def __init__(self, empty: bool) -> None:
        self.empty = empty


def pasted_line_end(event: Any) -> bool:
    """True when this Enter is a line end inside pasted text: more keys arrived in the
    same read, so nobody typed them one by one. Terminals without bracketed paste send a
    paste as plain keys, and each of its line ends would otherwise send a message. The
    line feed of a CR LF pair is dropped, so one line end stays one."""
    from prompt_toolkit.keys import Keys

    queue = event.app.key_processor.input_queue
    waiting = [press for press in queue if press.key not in (Keys.CPRResponse, Keys.SIGINT)]
    if not waiting:
        return False
    if queue and queue[0].key == Keys.ControlJ:
        queue.popleft()
    return True


def build_key_bindings() -> KeyBindings:
    """Inline chat bindings: Enter submits, Alt+Enter / Ctrl+J insert a newline."""
    from prompt_toolkit.filters import is_searching
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent

    keys = KeyBindings()

    @keys.add("c-c", eager=True)
    @keys.add("<sigint>", eager=True)
    def interrupt(event: KeyPressEvent) -> None:
        event.app.exit(
            exception=PromptInterrupt(empty=not event.current_buffer.text),
            style="class:aborting",
        )

    @keys.add("escape", "enter", filter=~is_searching)
    def _alt_enter(event: KeyPressEvent) -> None:
        event.current_buffer.insert_text("\n")

    @keys.add("c-j", filter=~is_searching)
    def _ctrl_j(event: KeyPressEvent) -> None:
        event.current_buffer.insert_text("\n")

    @keys.add("enter", filter=~is_searching)
    def _enter(event: KeyPressEvent) -> None:
        buf = event.current_buffer
        if buf.document.text_before_cursor.endswith("\\") and not buf.document.text_after_cursor:
            buf.delete_before_cursor(1)
            buf.insert_text("\n")
            return
        if pasted_line_end(event):
            buf.insert_text("\n")
            return
        state = buf.complete_state
        if state is not None and state.current_completion is not None:
            buf.apply_completion(state.current_completion)
            return
        buf.validate_and_handle()

    return keys


def build_history(history: Path | History | None = None) -> History:
    """Persistent file-backed history (loaded in a thread) or in-memory history."""
    from prompt_toolkit.history import FileHistory, InMemoryHistory, ThreadedHistory

    class ChatHistory(FileHistory):
        def load_history_strings(self) -> Iterable[str]:
            with contextlib.suppress(OSError):
                yield from super().load_history_strings()

        def store_string(self, string: str) -> None:
            with contextlib.suppress(OSError):
                Path(os.fsdecode(self.filename)).parent.mkdir(parents=True, exist_ok=True)
                super().store_string(string)

    if isinstance(history, Path):
        return ThreadedHistory(ChatHistory(history))
    return history if history is not None else InMemoryHistory()


def build_prompt_session(
    *,
    history: Path | History | None = None,
    workspace: Path | None = None,
    home: Path | None = None,
    encoding: str | None = None,
    input: Input | None = None,
    output: Output | None = None,
    skills: bool = True,
) -> PromptSession[str]:
    """Create a configured inline PromptSession (testable with PipeInput + DummyOutput)."""
    from karox6.tui_completion import CompletionPromptSession

    store = build_history(history)
    more = _glyphs(encoding or getattr(sys.stdout, "encoding", None))["more"]
    resolved_home = home or (history.parent if isinstance(history, Path) else None)
    return CompletionPromptSession(
        history=store,
        multiline=True,
        prompt_continuation=lambda _w, _n, _wrap: more,
        key_bindings=build_key_bindings(),
        completer=build_completer(workspace=workspace, home=resolved_home, skills=skills),
        complete_while_typing=True,
        complete_in_thread=True,
        reserve_space_for_menu=6,
        input=input,
        output=output,
    )


def terminal_io(
    history: Path | None,
    *,
    workspace: Path | None = None,
    home: Path | None = None,
    skills: bool = True,
) -> tuple[ReadLine, ReadLine]:
    """Prompt readers: prompt_toolkit (history, editing) if installed, else input()."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return _plain_message, _plain_read  # piped input: no line editor
    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.patch_stdout import patch_stdout
    except ImportError:
        # Never degrade silently: without it there is no completion, history or live status.
        sys.stderr.write(
            "KaroX: prompt_toolkit is missing, so the chat runs in plain mode (no completion, "
            "history or live status). Reinstall KaroX with its dependencies to fix it.\n"
        )
        return _plain_message, _plain_read

    main = build_prompt_session(history=history, workspace=workspace, home=home, skills=skills)
    from karox6.tui_input import coalescing_input

    merged = coalescing_input(main.app.input)
    if merged is not main.app.input:
        main.app.input = merged
        main.app.ttimeoutlen = 0.12  # a merged paste is handed over this soon after its end
    answers: PromptSession[str] | None = None

    async def read_line(prompt: str) -> str:
        # Background work (an update, the bridge) may finish while this is open.
        with patch_stdout(raw=True):
            return await main.prompt_async(prompt)

    async def read_answer(prompt: str) -> str:
        from karox6.tui_terminal import question_bindings

        nonlocal answers
        if answers is None:
            answers = PromptSession(key_bindings=question_bindings())
            answers.app.ttimeoutlen = 0.12
        # Tool events of parallel calls may print while the question is open.
        with patch_stdout(raw=True):
            return await answers.prompt_async(prompt, handle_sigint=False)

    return read_line, read_answer


def secret_reader() -> ReadLine:
    """A prompt that hides what is typed (API keys)."""
    if sys.stdin.isatty() and sys.stdout.isatty():
        try:
            from prompt_toolkit import PromptSession

            from karox6.tui_terminal import question_bindings

            session: PromptSession[str] = PromptSession(key_bindings=question_bindings())
            session.app.ttimeoutlen = 0.12

            async def hidden(prompt: str) -> str:
                from prompt_toolkit.patch_stdout import patch_stdout

                with patch_stdout(raw=True):
                    return await session.prompt_async(prompt, is_password=True, handle_sigint=False)

            return hidden
        except ImportError:
            pass

    async def fallback(prompt: str) -> str:
        if not sys.stdin.isatty():
            # Input from a pipe: getpass on Windows waits for the keyboard all the same.
            return await _plain_read(prompt)
        import getpass

        return await asyncio.to_thread(getpass.getpass, prompt)

    return fallback


async def _plain_message(prompt: str) -> str:
    """A chat message without a line editor: a trailing backslash continues it on the
    next line (the editors do that themselves, before the message is sent)."""
    more = _glyphs(getattr(sys.stdout, "encoding", None))["more"]
    lines = [await _plain_read(prompt)]
    while lines[-1].endswith("\\"):
        lines[-1] = lines[-1][:-1]
        try:
            lines.append(await _plain_read(more))
        except KeyboardInterrupt as exc:
            raise PromptInterrupt(empty=False) from exc
    return "\n".join(lines)


async def _plain_read(prompt: str) -> str:
    return await asyncio.to_thread(_plain_input, prompt)


def _plain_input(prompt: str) -> str:
    stream = getattr(sys.stdin, "buffer", None)
    if sys.stdin.isatty() or stream is None:
        return input(prompt)
    stdout_write(prompt)
    data: bytes = stream.readline()
    if not data:
        raise EOFError
    try:
        line = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        line = data.decode(sys.stdin.encoding or "utf-8", errors="replace")
    return line.removesuffix("\n").removesuffix("\r")


def color_enabled(stream: Any = None) -> bool:
    stream = stream or sys.stdout
    if os.environ.get("NO_COLOR"):
        return False
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


def stdout_write(text: str) -> None:
    if not sys.stdout.isatty():
        text = _plain_text(text)
    elif sys.platform == "win32" and "\x1b" in text:
        # Win32Output sets native attributes in conhost and negotiates VT mode in
        # Windows Terminal. Direct writes of SGR codes may appear literally.
        if sys.stdout is sys.__stdout__:
            try:
                from prompt_toolkit import print_formatted_text
                from prompt_toolkit.application import get_app_session
                from prompt_toolkit.formatted_text import ANSI
            except ImportError:
                pass
            else:
                if text.startswith(CLEAR_SCREEN):
                    output = get_app_session().output
                    output.erase_screen()
                    output.cursor_goto(0, 0)
                    output.flush()
                    text = text.removeprefix(CLEAR_SCREEN)
                print_formatted_text(ANSI(text), end="")
                return
        text = _plain_text(text)
    sys.stdout.write(text)
    sys.stdout.flush()
