"""A real KaroX process on a pseudo terminal."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from tests.fake_model import FakeModel, Reply
from tests.term import Terminal, ctrl_c_hook

SRC = Path(__file__).resolve().parents[1] / "src"
PUSH = ("bash", {"command": "git push --force origin main"})  # needs approval (git.push-force)
ACTIVITY = re.compile(r"\d+\.\ds · esc stop")


@dataclass
class Chat:
    term: Terminal
    model: FakeModel
    ws: Path
    home: Path

    def say(self, text: str, expect: str, timeout: float = 30.0) -> str:
        self.term.line(text)
        return self.term.wait(expect, timeout)

    def idle(self) -> bool:
        """No turn is running: the activity line shows no "12.3s · esc stop"."""
        return not any(ACTIVITY.search(line) for line in self.term.lines()[-6:])

    def turn(self, text: str, timeout: float = 30.0) -> str:
        """Send a message and wait until its turn has ended (the model was asked and the
        status bar is quiet again)."""
        asked = len(self.model.requests)
        self.term.line(text)
        self.term.wait(lambda _s: len(self.model.requests) > asked and self.idle(), timeout)
        return self.term.text()

    def last_user_message(self) -> object:
        return self.model.requests[-1]["messages"][-1]["content"]


def typed(term: Terminal) -> list[str]:
    """The lines inside the input box (between its top edge and its lower edge), without
    the frame: what the user has typed, after the prompt."""
    return typed_in(term.lines())


def typed_in(lines: list[str]) -> list[str]:
    top = max(i for i, line in enumerate(lines) if line.startswith("╭"))
    bottom = max(i for i, line in enumerate(lines) if line.startswith("╰"))
    return [line[2:].rstrip().removesuffix("│").rstrip() for line in lines[top + 1 : bottom]]


def status(term: Terminal) -> str:
    return term.lines()[-1]


def activity(term: Terminal) -> str:
    return term.lines()[-5]


class Launcher:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.ws = tmp_path / "ws"
        self.home = tmp_path / "home"
        self.ws.mkdir()
        (self.ws / "hello.py").write_text("print('hi')\n", encoding="utf-8")
        (self.ws / "docs").mkdir()
        (self.ws / "docs" / "заметки.md").write_text("# Заметки\nтекст\n", encoding="utf-8")
        self.opened: list[tuple[Terminal, FakeModel]] = []

    def git_init(self) -> None:
        for args in (
            ["init", "-q", "-b", "main"],
            ["add", "-A"],
            ["-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "-m", "init"],
        ):
            subprocess.run(
                ["git", *args],
                cwd=self.ws,
                check=True,
                capture_output=True,
                stdin=subprocess.DEVNULL,
            )

    def env(self, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("KAROX_", "NO_COLOR"))}
        env.pop("PYTHONUTF8", None)
        env.update(
            KAROX_HOME=str(self.home),
            KAROX_API_KEY="test-key",
            KAROX_MODEL_CATALOG="0",
            KAROX_SKILLS="0",
            KAROX_HOOKS="0",
            KAROX_BROWSER="0",
            PYTHONPATH=str(SRC),
            TERM="xterm-256color",
        )
        env.update(extra)
        return env

    def interruptible(self, at: str = "") -> dict[str, str]:
        """The environment of a chat that takes Ctrl+C as a user's does (term.ctrl_c_hook);
        with ``at`` ("<name>:<how>") it interrupts itself at that point of its start."""
        path = os.pathsep.join([ctrl_c_hook(self.tmp / "hook"), str(SRC)])
        return self.env(PYTHONPATH=path, **({"TEST_SIGINT_AT": at} if at else {}))

    def start(
        self,
        replies: list[Reply],
        *,
        args: tuple[str, ...] = (),
        model: bool = True,
        rows: int = 30,
        cols: int = 100,
        ready: str | None = "Type a task to start.",
        env: dict[str, str] | None = None,
        watch: tuple[str, ...] = (),
    ) -> Chat:
        fake = FakeModel(replies)
        fake.__enter__()
        argv = [sys.executable, "-m", "karox6", "chat", "--home", str(self.home)]
        argv += ["--cwd", str(self.ws), "--no-mcp", *args]
        if model:
            argv += ["--model", "fake", "--base-url", fake.url]
        term = Terminal(
            argv, rows=rows, cols=cols, env=env or self.env(), cwd=str(self.ws), watch=watch
        )
        self.opened.append((term, fake))
        if ready:
            term.wait(ready, 30)
        return Chat(term, fake, self.ws, self.home)

    def close(self) -> None:
        for term, fake in self.opened:
            term.close()
            fake.__exit__(None, None, None)


@pytest.fixture
def launch(tmp_path: Path) -> Iterator[Launcher]:
    launcher = Launcher(tmp_path)
    try:
        yield launcher
    finally:
        launcher.close()
