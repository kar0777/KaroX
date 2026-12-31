"""A chat with a scripted model."""

from __future__ import annotations

import asyncio
from pathlib import Path

from tests.scripted import ScriptedProvider

from karox6.core.config import SessionConfig
from karox6.tools.png import encode_png
from karox6.tui import ChatApp


class Term:
    """Scripted terminal: each line is text, or a callable run right before it is read."""

    def __init__(self, lines):
        self.lines = list(lines)
        self.out = []

    async def read_line(self, prompt):
        if not self.lines:
            raise EOFError
        line = self.lines.pop(0)
        if callable(line):
            line()
            return await self.read_line(prompt)
        return line

    def write(self, text):
        self.out.append(text)

    @property
    def text(self):
        return "".join(self.out)


def chat(tmp_path, turns, lines, **kwargs):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    term = Term(lines)
    provider = ScriptedProvider(list(turns))
    app = ChatApp(
        config=SessionConfig(model="test", workspace=ws, home=tmp_path / "home"),
        provider=provider,
        read_line=term.read_line,
        write=term.write,
        **kwargs,
    )
    assert asyncio.run(app.run()) == 0
    return app, provider, term, ws


def png(path: Path, width=2, height=2) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode_png(width, height, bytes([200, 30, 30]) * (width * height)))
    return path


PNG = b"\x89PNG\r\n\x1a\n" + b"picture"
