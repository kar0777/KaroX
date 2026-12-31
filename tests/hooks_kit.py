"""Hook scripts and a run that uses them."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from tests.scripted import ScriptedProvider, Turn

from karox6.core import events as ev
from karox6.core.config import SessionConfig
from karox6.core.session import Session

PY = Path(sys.executable).as_posix()


def script(folder: Path, name: str, body: str) -> str:
    """A Python hook script; returns the command that runs it."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text("import json, sys\nevent = json.load(sys.stdin)\n" + body, encoding="utf-8")
    return f'"{PY}" "{path.as_posix()}"'


def hooks_file(home: Path, table: dict) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "hooks.json").write_text(json.dumps({"hooks": table}), encoding="utf-8")


def one(command: str, matcher: str = "", timeout: float | None = None) -> list:
    hook: dict = {"type": "command", "command": command}
    if timeout is not None:
        hook["timeout"] = timeout
    return [{"matcher": matcher, "hooks": [hook]}]


def make_session(tmp_path: Path, turns: list[Turn]) -> tuple[Session, ScriptedProvider]:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    config = SessionConfig(model="m", workspace=ws, home=tmp_path / "home", hooks=True)
    provider = ScriptedProvider(turns)
    return Session(config, provider), provider


def run(session: Session, prompt: str) -> list[ev.Event]:
    async def go() -> list[ev.Event]:
        return [e async for e in session.run(prompt)]

    return asyncio.run(go())


def tool_results(provider: ScriptedProvider) -> list[str]:
    last = provider.requests[-1]
    return [m.content for m in last.messages if m.role == "tool"]
