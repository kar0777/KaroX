"""The browser tool's context, and what a browser leaves behind."""

from __future__ import annotations

import tempfile
from pathlib import Path

from karox6.tools.base import ToolContext
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.shell import detect_shell


def make_ctx(ws: Path) -> ToolContext:
    return ToolContext(
        workspace=ws,
        session_dir=ws / ".s",
        files=FileTracker(ws),
        jobs=JobManager(),
        shell=detect_shell(),
    )


def own_temp(monkeypatch, tmp_path) -> Path:
    """A temp folder of the test's own: other tests take pictures at the same time."""
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def leftovers(folder: Path) -> list[str]:
    return [p.name for p in folder.glob("karox-shot-*")]
