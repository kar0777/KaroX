"""The full-screen chat in a test: its screen, its keys, and what is painted."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import sys
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path

from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.input import PipeInput, create_pipe_input
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import DummyOutput
from tests.scripted import ScriptedProvider, Turn

from karox6.core.config import SessionConfig
from karox6.tui import ChatApp
from karox6.tui_app import FullScreenTui


class ScreenOutput(DummyOutput):
    """DummyOutput that records alternate-screen, mouse, resize and frame text."""

    def __init__(self, rows: int = 24, columns: int = 100) -> None:
        self.size = Size(rows=rows, columns=columns)
        self.frames: list[str] = []
        self.alt_entered = 0
        self.alt_left = 0
        self.in_alt_screen = False
        self.mouse_enabled = 0
        self.mouse_disabled = 0
        self.rendered_sizes: set[Size] = set()

    def write(self, data: str) -> None:
        self.frames.append(data)

    def write_raw(self, data: str) -> None:
        self.frames.append(data)

    def enter_alternate_screen(self) -> None:
        self.alt_entered += 1
        self.in_alt_screen = True

    def quit_alternate_screen(self) -> None:
        self.alt_left += 1
        self.in_alt_screen = False

    def enable_mouse_support(self) -> None:
        self.mouse_enabled += 1

    def disable_mouse_support(self) -> None:
        self.mouse_disabled += 1

    def get_size(self) -> Size:
        return self.size

    def flush(self) -> None:
        self.rendered_sizes.add(self.size)

    @property
    def text(self) -> str:
        return "".join(self.frames)


def timed[**P](test: Callable[P, Coroutine[object, object, None]]) -> Callable[P, None]:
    """An async test with a time limit, so that a bug fails fast instead of hanging."""

    @functools.wraps(test)
    def run(*args: P.args, **kwargs: P.kwargs) -> None:
        asyncio.run(asyncio.wait_for(test(*args, **kwargs), timeout=15.0))

    return run


@contextlib.contextmanager
def full_screen(
    tmp_path: Path,
    *,
    rows: int = 24,
    columns: int = 100,
    workspace: Path | None = None,
    **kwargs: object,
) -> Iterator[tuple[FullScreenTui, PipeInput, ScreenOutput]]:
    """The app on a screen of its own, with the keys to type on."""
    out = ScreenOutput(rows, columns)
    with create_pipe_input() as keys:
        ui = FullScreenTui(
            workspace=workspace or tmp_path,
            home=tmp_path / "home",
            input=keys,
            output=out,
            complete_in_thread=False,
            **kwargs,  # type: ignore[arg-type]
        )
        yield ui, keys, out


async def eventually(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def send_terminal_text(keys, text: str) -> None:
    if sys.platform == "win32":
        keys.send_text(text)
        return
    fd = keys.pipe.write_fd
    os.set_blocking(fd, False)
    data = memoryview(text.encode("utf-8"))
    while data:
        try:
            written = os.write(fd, data)
        except BlockingIOError:
            written = 0
        if written:
            data = data[written:]
        else:
            await asyncio.sleep(0.001)


def rendered_rows(ui: FullScreenTui) -> list[str]:
    """Extract the currently painted lines from prompt_toolkit's rendered Screen."""
    screen = ui.app.renderer.last_rendered_screen
    if screen is None:
        return []
    rows = ui.app.output.get_size().rows
    cols = ui.app.output.get_size().columns
    out: list[str] = []
    for y in range(rows):
        row = screen.data_buffer[y]
        out.append("".join(row[x].char for x in range(cols)))
    return out


def make_full_app(
    tmp_path: Path,
    turns: list[Turn],
    ui: FullScreenTui,
    *,
    config_kwargs: dict[str, object] | None = None,
    **kwargs: object,
) -> tuple[ChatApp, ScriptedProvider]:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = SessionConfig(
        model="test-model",
        workspace=ws,
        home=tmp_path / "home",
        stream_deltas=True,
        **(config_kwargs or {}),  # type: ignore[arg-type]
    )
    provider = ScriptedProvider(list(turns))
    app = ChatApp(
        config=cfg,
        provider=provider,
        read_line=ui.read_line,
        read_answer=ui.dialogs.answer,
        read_secret=ui.dialogs.secret,
        write=ui.write,
        display_factory=ui.turn_display,
        color=True,
        **kwargs,  # type: ignore[arg-type]
    )
    ui.attach_app(app)
    return app, provider


def mouse(x: int, y: int, kind: MouseEventType, button: MouseButton) -> MouseEvent:
    return MouseEvent(
        position=Point(x=x, y=y), event_type=kind, button=button, modifiers=frozenset()
    )


def png(path: Path) -> Path:
    from karox6.tools.png import encode_png

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode_png(4, 3, bytes([10, 200, 30]) * 12))
    return path
