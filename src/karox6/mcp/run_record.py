"""One run of the agent as MCP clients see it."""

from __future__ import annotations

import asyncio
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from karox6.core.session import Session
from karox6.tools.base import ApprovalRequest
from karox6.tools.files import is_generated

FIELD_CAP = 2000
COMMAND_CAP = 20_000  # of a command to be approved: whoever says yes must see what it does


@dataclass(slots=True)
class PendingApproval:
    approval_id: str
    request: ApprovalRequest
    future: asyncio.Future[bool]

    def view(self) -> dict[str, str]:
        return {
            "approval_id": self.approval_id,
            "tool": self.request.tool,
            "command": _middle_cut(self.request.summary, COMMAND_CAP),
            "rule": self.request.rule,
            "reason": self.request.reason,
        }


@dataclass(slots=True)
class Run:
    run_id: str
    session: Session
    task: str
    request_id: str | None
    started: float = field(default_factory=time.time)
    finished: float | None = None
    status: str = "running"
    reason: str = ""
    final_text: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)
    dropped: int = 0
    pending: dict[str, PendingApproval] = field(default_factory=dict)
    worker: asyncio.Task[None] | None = None
    tick: asyncio.Event = field(default_factory=asyncio.Event)
    approvals: int = 0
    calls: dict[str, str] = field(default_factory=dict)  # call id -> argument digest

    @property
    def running(self) -> bool:
        return self.status == "running"

    def notify(self) -> None:
        self.tick.set()
        self.tick = asyncio.Event()

    def summary(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "session_id": self.session.session_id,
            "status": self.status,
            "workspace": str(self.session.workspace),
            "task": capped(self.task, 300),
            "started": _iso(self.started),
            "finished": _iso(self.finished) if self.finished else None,
            "pending_approvals": [p.view() for p in self.pending.values()],
        }


def git_diff(workspace: Path, base: str | None = "HEAD") -> tuple[str | None, list[str]]:
    def git(*args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        # never inherit stdin (the stdio MCP pipe): DEVNULL, or the given input
        return subprocess.run(
            ["git", "-C", str(workspace), *args],
            stdin=subprocess.DEVNULL if input_text is None else None,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )

    try:
        inside = git("rev-parse", "--is-inside-work-tree")
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return None, []
        ref = base
        if ref is None:
            empty = git("hash-object", "-t", "tree", "--stdin", input_text="")
            ref = empty.stdout.strip() if empty.returncode == 0 and empty.stdout.strip() else "HEAD"
        diff = git("diff", ref, "--no-color", "--", ".")
        if diff.returncode != 0:  # no commits yet
            diff = git("diff", "--no-color", "--", ".")
        # -z: names as they are (core.quotePath would print "Ж.txt" as "\320\226.txt").
        untracked = git("ls-files", "-z", "--others", "--exclude-standard", "--", ".")
    except (OSError, subprocess.TimeoutExpired):
        return None, []
    paths = [line for line in untracked.stdout.split("\0") if line and not is_generated(line)]
    return diff.stdout, paths[:500]


def shrink(value: Any) -> Any:
    if isinstance(value, str):
        return capped(value, FIELD_CAP)
    if isinstance(value, list):
        return [shrink(v) for v in value[:50]]
    if isinstance(value, dict):
        return {k: shrink(v) for k, v in value.items()}
    return value


def capped(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 40] + f"... [{len(text) - limit + 40} chars cut]"


def _middle_cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    hidden = len(text) - 2 * half
    return f"{text[:half]}\n[... {hidden} CHARACTERS NOT SHOWN ...]\n{text[-half:]}"


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
