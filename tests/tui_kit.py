"""A chat on a fake terminal."""

from __future__ import annotations

from tests.scripted import ScriptedProvider

from karox6.core.config import SessionConfig
from karox6.tui import ChatApp


class FakeTerm:
    def __init__(self, lines=(), answers=()):
        self.lines = list(lines)
        self.answers = list(answers)
        self.prompts = []
        self.out = []

    async def read_line(self, prompt):
        self.prompts.append(prompt)
        if not self.lines:
            raise EOFError
        return self.lines.pop(0)

    async def read_answer(self, prompt):
        self.prompts.append(prompt)
        return self.answers.pop(0)

    def write(self, text):
        self.out.append(text)

    @property
    def text(self):
        return "".join(self.out)


def make_app(tmp_path, turns, term, *, config_kwargs=None, **kwargs):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    cfg = SessionConfig(model="test", workspace=ws, home=tmp_path / "home", **(config_kwargs or {}))
    provider = ScriptedProvider(list(turns))
    app = ChatApp(
        config=cfg,
        provider=provider,
        read_line=term.read_line,
        read_answer=term.read_answer,
        write=term.write,
        **kwargs,
    )
    return app, provider


def tool_results(session):
    return [m.content for m in session.messages if m.role == "tool"]
