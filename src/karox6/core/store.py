"""Session persistence: one append-only JSONL file per session, enough to resume.

Records: ``meta`` (once), ``message``, ``usage``, ``reset`` (full message list after a
compaction), ``event`` (run_finished). Loading replays them in order.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from karox6.core.messages import Message, ToolCall, Usage
from karox6.settings import default_home as default_home  # noqa: PLC0414

_SESSION_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}")


def new_session_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def valid_session_id(session_id: str) -> bool:
    """A plain directory name: an id from a client can never point outside the store."""
    return bool(_SESSION_ID.fullmatch(session_id)) and ".." not in session_id


@dataclass(slots=True)
class LoadedSession:
    session_id: str
    meta: dict[str, Any]
    messages: list[Message] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    cost_usd: float = 0.0

    def replay(self, record: dict[str, Any]) -> None:
        kind = record.get("kind")
        if kind == "meta":
            self.meta = record
        elif kind == "message":
            self.messages.append(Message.from_dict(record["message"]))
        elif kind == "reset":
            self.messages = [Message.from_dict(m) for m in record["messages"]]
        elif kind == "usage":
            self.usage.add(Usage.from_dict(record.get("usage") or {}))
            self.cost_usd += float(record.get("cost_usd") or 0.0)


class SessionStore:
    def __init__(self, home: Path, session_id: str) -> None:
        self.home = home
        self.session_id = session_id
        self.dir = home / "sessions" / session_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "session.jsonl"
        self._end_torn_line()

    def _end_torn_line(self) -> None:
        """A crash may have cut the last line; what comes next must not be glued to it."""
        try:
            with self.path.open("rb+") as fh:
                if not fh.seek(0, 2):
                    return
                fh.seek(-1, 2)
                if fh.read(1) != b"\n":
                    fh.write(b"\n")
        except OSError:
            return  # a new session has no file yet

    def append(self, kind: str, **data: Any) -> None:
        record = {"kind": kind, "ts": round(time.time(), 3), **data}
        line = json.dumps(record, ensure_ascii=False, default=str)
        # errors="replace": a stray surrogate in a tool result must not end the session.
        with self.path.open("a", encoding="utf-8", errors="replace", newline="\n") as fh:
            fh.write(line + "\n")

    def message(self, message: Message) -> None:
        self.append("message", message=message.to_dict())

    def reset(self, messages: list[Message]) -> None:
        self.append("reset", messages=[m.to_dict() for m in messages])

    @staticmethod
    def first_prompt(home: Path, session_id: str) -> str:
        """The system prompt the conversation began with (none in sessions before b11)."""
        try:
            with (home / "sessions" / session_id / "session.jsonl").open("rb") as fh:
                return str(json.loads(fh.readline()).get("system_prompt") or "")
        except (OSError, ValueError, AttributeError):
            return ""

    @staticmethod
    def load(home: Path, session_id: str) -> LoadedSession:
        path = home / "sessions" / session_id / "session.jsonl"
        if not valid_session_id(session_id) or not path.is_file():
            raise FileNotFoundError(f"no session {session_id!r} under {home / 'sessions'}")
        loaded = LoadedSession(session_id=session_id, meta={})
        # Split on "\n" only: splitlines() also breaks on U+2028 and other separators
        # that json.dumps(ensure_ascii=False) leaves inside strings.
        for line in path.read_text(encoding="utf-8", errors="replace").split("\n"):
            if not line.strip():
                continue
            # A line torn by a crash, a full disk or a power cut costs that line, not the session.
            with contextlib.suppress(ValueError, KeyError, TypeError, AttributeError):
                loaded.replay(json.loads(line))
        # A crash between an assistant tool call and its results leaves dangling calls:
        # answer them (outcome unknown) so providers accept the history. The results that did
        # arrive stay: their effects (edited files) are on disk either way.
        loaded.messages = close_dangling_calls(loaded.messages)
        return loaded

    @staticmethod
    def latest(home: Path, exclude: str | None = None, workspace: Path | None = None) -> str | None:
        """The most recently active session that has messages (not ``exclude``)."""
        ids = active_sessions(home, exclude=exclude, workspace=workspace)
        return ids[0] if ids else None


def _same_dir(a: str, b: Path) -> bool:
    try:
        return bool(a) and Path(a).resolve() == b.resolve()
    except OSError:
        return False


def active_sessions(
    home: Path, exclude: str | None = None, workspace: Path | None = None
) -> list[str]:
    """Session ids with at least one message, most recently active first (only those of
    ``workspace`` when given)."""
    root = home / "sessions"
    if not root.is_dir():
        return []
    found: list[tuple[int, str]] = []
    for entry in root.iterdir():
        path = entry / "session.jsonl"
        if entry.name == exclude or ".agent-" in entry.name or not path.is_file():
            continue
        try:
            with path.open("rb") as fh:
                meta = fh.readline()
                if not fh.readline().strip():
                    continue  # created but never used
            if workspace is not None and not _same_dir(_meta_workspace(meta), workspace):
                continue
            found.append((path.stat().st_mtime_ns, entry.name))
        except OSError:
            continue
    return [name for _, name in sorted(found, reverse=True)]


def _meta_workspace(line: bytes) -> str:
    try:
        record = json.loads(line)
    except ValueError:
        return ""
    return str(record.get("workspace") or "") if isinstance(record, dict) else ""


CANCELLED_RESULT = "[cancelled by the user before this call finished]"
# A loaded session's open calls: the process may have been killed after the call ran but
# before its result was written, so "cancelled" could make the model repeat a side effect.
UNKNOWN_RESULT = (
    "[the session stopped before this call's result was recorded: it may or may not have "
    "run. Check its effects (files, processes) before running it again]"
)


def close_dangling_calls(messages: list[Message]) -> list[Message]:
    """``messages`` with every assistant turn's unanswered tool calls answered as of
    unknown outcome, right after that turn's results (results that did arrive are kept).

    Every turn, not only the last: a resumed session appends after the repaired turn,
    and the repair itself lives only in memory, so the next load sees the gap mid-history.
    A result whose call is lost goes too: an API refuses the whole history for it.
    """
    out: list[Message] = []
    waiting: list[ToolCall] = []  # calls of the last assistant turn without a result

    def close() -> None:
        for call in waiting:
            out.append(
                Message("tool", UNKNOWN_RESULT, tool_call_id=call.id, name=call.name, is_error=True)
            )
        waiting.clear()

    for message in messages:
        if message.role == "tool":
            made = next((c for c in waiting if c.id == message.tool_call_id), None)
            if made is not None:
                waiting.remove(made)
                out.append(message)
            continue
        close()
        out.append(message)
        waiting.extend(message.tool_calls)
    close()
    return out


def resume_kwargs(
    home: Path, ref: str, *, exclude: str | None = None, workspace: Path | None = None
) -> dict[str, Any]:
    """Session keyword arguments that continue saved session ``ref`` (an id or 'last').

    With ``workspace``, 'last' means the last session of that project, and a session of
    another project is refused: its history (paths, edits, results) describes other files.
    """
    if ref == "last":
        session_id = SessionStore.latest(home, exclude=exclude, workspace=workspace)
    else:
        session_id = ref
    if not session_id:
        where = f" for {workspace}" if workspace is not None else f" under {home}"
        raise ValueError(f"no session to resume{where}")
    loaded = SessionStore.load(home, session_id)
    origin = str(loaded.meta.get("workspace") or "")
    if workspace is not None and origin and not _same_dir(origin, workspace):
        raise ValueError(
            f"session {session_id} belongs to {origin}; run karox there to continue it"
        )
    return {
        "session_id": session_id,
        "messages": loaded.messages,
        "usage": loaded.usage,
        "cost_usd": loaded.cost_usd,
    }


def _task_line(line: str) -> str:
    """The first line the user wrote in this record; a fork has its history in one."""
    with contextlib.suppress(ValueError, TypeError, AttributeError):  # a damaged line has none
        record = json.loads(line)
        said = record.get("messages") if record.get("kind") == "reset" else [record.get("message")]
        for message in said or []:
            if not message or message.get("role") != "user":
                continue
            text = str(message.get("content") or "").strip()
            if text and not (message.get("meta") or {}).get("kind"):
                return text.splitlines()[0][:100]
    return ""


def recent_sessions(
    home: Path, limit: int = 10, workspace: Path | None = None
) -> list[tuple[str, str]]:
    """(session id, first line of its first task), most recently active first."""
    root = home / "sessions"
    out: list[tuple[str, str]] = []
    for session_id in active_sessions(home, workspace=workspace)[:limit]:
        title = ""
        try:
            with (root / session_id / "session.jsonl").open(
                encoding="utf-8", errors="replace"
            ) as fh:
                title = next(filter(None, map(_task_line, itertools.islice(fh, 200))), "")
        except OSError:
            pass
        out.append((session_id, title))
    return out
