"""Repositories and runs of the guard tests."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest

from karox6.core import events as ev
from karox6.core.session import Session

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def git(ws: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=ws, check=True, capture_output=True, stdin=subprocess.DEVNULL
    )


def make_repo(tmp_path: Path, files: dict[str, str] | None = None, *, name: str = "ws") -> Path:
    ws = tmp_path / name
    ws.mkdir()
    git(ws, "init", "-q")
    git(ws, "config", "user.email", "t@example.com")
    git(ws, "config", "user.name", "t")
    initial = files or {"app.py": "def f():\n    return 1\n", "tests/test_app.py": "assert True\n"}
    for rel, content in initial.items():
        path = ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git(ws, "add", ".")
    git(ws, "commit", "-qm", "init")
    return ws


def run(session: Session, prompt: str = "task") -> list[ev.Event]:
    async def collect() -> list[ev.Event]:
        return [e async for e in session.run(prompt)]

    return asyncio.run(collect())


def finished(events: list[ev.Event]) -> ev.RunFinished:
    assert isinstance(events[-1], ev.RunFinished)
    return events[-1]
