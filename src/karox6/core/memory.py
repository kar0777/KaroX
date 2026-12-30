"""What a new session is told about the earlier ones in the same project: read from their
records, so nothing else has to be stored or kept up to date."""

from __future__ import annotations

import json
from contextlib import suppress
from pathlib import Path

from karox6.core.rules import touched
from karox6.core.store import recent_sessions

SESSIONS = 5


def earlier_work(home: Path, workspace: Path, session_id: str) -> str:
    """The project's last sessions: the day, the task and the files they worked on."""
    lines = []
    for name, asked in recent_sessions(home, SESSIONS + 1, workspace):
        if name == session_id or not asked:
            continue
        files = ", ".join(_edited(home / "sessions" / name / "session.jsonl", workspace)[:6])
        lines.append(f"- {name[:8]} {asked!r}" + (f", worked on {files}" if files else ""))
    title = f"Earlier sessions in this project, newest first (whole: {home / 'sessions'}):"
    return "\n".join([title, *lines[:SESSIONS]]) if lines else ""


def _edited(session: Path, workspace: Path) -> list[str]:
    files: dict[str, None] = {}
    with suppress(OSError), session.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if '"tool_calls"' in line:
                with suppress(ValueError, KeyError, TypeError, AttributeError):
                    for call in json.loads(line)["message"]["tool_calls"]:
                        if call["name"] in ("edit", "write", "apply_patch"):
                            paths = touched(call["name"], json.loads(call["arguments"]))
                            files.update(dict.fromkeys(_short(p, workspace) for p in paths))
    return list(files)


def _short(path: str, workspace: Path) -> str:
    with suppress(ValueError):
        return Path(path).relative_to(workspace).as_posix()
    return path
