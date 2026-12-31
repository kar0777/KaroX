"""What a new session is told about the earlier ones in the same project: read from their
records, so nothing else has to be stored or kept up to date."""

from __future__ import annotations

import json
from contextlib import suppress
from pathlib import Path

from karox6.core.messages import Message
from karox6.core.rules import touched
from karox6.core.store import SessionStore, active_sessions

SESSIONS = 5
FILES = 6  # named of each session
PATH_CHARS = 200  # a longer one is no file of the project


def earlier_work(home: Path, workspace: Path, session_id: str) -> str:
    """The project's last sessions: the day, the task and the files they worked on."""
    lines = []
    for name in active_sessions(home, session_id, workspace)[:SESSIONS]:
        with suppress(OSError):
            messages = SessionStore.load(home, name).messages
            if task := _task(messages):
                files = ", ".join(_edited(messages, workspace)[:FILES])
                lines.append(f"- {name[:8]} {task!r}" + (f", worked on {files}" if files else ""))
    title = f"Earlier sessions in this project, newest first (whole: {home / 'sessions'}):"
    return "\n".join([title, *lines]) if lines else ""


def _task(messages: list[Message]) -> str:
    said = (m.content.strip() for m in messages if m.role == "user" and not m.meta.get("kind"))
    return next((text.splitlines()[0][:100] for text in said if text), "")


def _edited(messages: list[Message], workspace: Path) -> list[str]:
    """The files of the edits that worked, not of the refused, failed or stopped ones."""
    files: dict[str, None] = {}
    asked: dict[str, list[str]] = {}
    for message in messages:
        for call in message.tool_calls:
            if call.name in ("edit", "write", "apply_patch"):
                with suppress(ValueError, TypeError, AttributeError):
                    asked[call.id] = touched(call.name, json.loads(call.arguments))
        if message.role == "tool":
            paths = asked.pop(message.tool_call_id or "", [])
            if not message.is_error:
                short = (_short(p, workspace) for p in paths if len(p) <= PATH_CHARS)
                files.update(dict.fromkeys(short))
    return list(files)


def _short(path: str, workspace: Path) -> str:
    with suppress(ValueError):
        return Path(path).relative_to(workspace).as_posix()
    return path
