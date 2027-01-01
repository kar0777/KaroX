"""Tool contract, the context tools run in, and argument validation."""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from karox6.core.events import Event
    from karox6.tools.baseline import Baseline
    from karox6.tools.broadrun import BroadRuns
    from karox6.tools.files import FileTracker
    from karox6.tools.finalcheck.later import Later
    from karox6.tools.jobs import JobManager
    from karox6.tools.shell import ShellInfo

# Buttons whose click may spend money or commit to something: asked first.
PAYMENT = re.compile(
    r"\b(buy|pay|purchase|checkout|check out|place (an )?order|order now|subscribe|"
    r"confirm (and )?pay|donate)\b|оплат|купить|заказать|оформить заказ|подписаться",
    re.IGNORECASE,
)


@dataclass(slots=True)
class ToolResult:
    content: str
    is_error: bool = False
    meta: dict[str, Any] = field(default_factory=dict)
    # Picture files the result shows (a screenshot, an image file read): the session
    # copies them and a model that takes pictures sees them after the result.
    images: list[Path] = field(default_factory=list)


def failure(text: str) -> ToolResult:
    return ToolResult(f"Error: {text}", is_error=True)


def int_arg(args: dict[str, Any], key: str, default: int) -> int:
    value = args.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else default


@dataclass(slots=True)
class ApprovalRequest:
    tool: str
    summary: str  # what would run, e.g. the shell command
    rule: str  # matched rule id
    reason: str  # human explanation of the rule


Approver = Callable[[ApprovalRequest], Awaitable[bool]]


async def deny_all(_request: ApprovalRequest) -> bool:
    return False


@dataclass(slots=True)
class ToolContext:
    workspace: Path
    session_dir: Path
    files: FileTracker
    jobs: JobManager
    shell: ShellInfo
    approve: Approver = deny_all
    emit: Callable[[Event], None] = lambda _event: None
    env: dict[str, str] = field(default_factory=dict)
    deadline: float | None = None  # time.monotonic() at which the run's time limit ends
    original: Baseline | None = None  # the code as the session found it (final_check)
    broad_runs: BroadRuns | None = None  # answers broad test runs with final_check
    later: Later | None = None  # lets a long final_check go on after the answer (chat)
    result_chars: int = 60_000  # of one result, less with a small model window

    def wait_cap_s(self, wanted_s: float) -> float:
        """``wanted_s`` cut to the time left in the run (never longer than asked)."""
        if self.deadline is None:
            return wanted_s
        return min(wanted_s, max(self.deadline - time.monotonic(), 0.05))

    @property
    def spill_dir(self) -> Path:
        path = self.session_dir / "spill"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def resolve(self, raw: str) -> Path:
        """Resolve a model-given path against the workspace (absolute paths pass through)."""
        if sys.platform == "win32" and self.shell.flavor == "git-bash":  # not WSL or pwsh
            raw = msys_to_windows(raw)
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = self.workspace / path
        return Path(os.path.normpath(path))


_MSYS_DRIVE = re.compile(r"^/([A-Za-z])(?:/|$)")


def msys_to_windows(raw: str) -> str:
    """``/d/work/a.py`` (Git Bash style, as the bash tool describes) -> ``D:/work/a.py``.

    Without this, Windows reads ``/d/work`` as a driveless rooted path and puts it on the
    workspace's drive (``D:/d/work``): a write would create a parallel tree. Any other
    path is returned unchanged."""
    return _MSYS_DRIVE.sub(lambda m: f"{m.group(1).upper()}:/", raw, count=1)


class Tool(Protocol):
    name: str
    description: str
    parameters: dict[str, Any]
    read_only: bool  # may run concurrently with other read-only calls

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult: ...


class ToolArgsError(ValueError):
    pass


_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
    "object": (dict,),
}


def parse_arguments(raw: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Parse model-produced JSON arguments and validate them against a flat schema.

    Lenient where the intent is unambiguous (``"120"`` for an integer, ``"true"``
    for a boolean, ``null`` for an optional field); strict otherwise, with one
    message listing every violation so the model can fix the call in one go.
    """
    text = raw.strip() or "{}"
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ToolArgsError(f"arguments are not valid JSON ({exc.msg} at char {exc.pos})") from exc
    if not isinstance(value, dict):
        raise ToolArgsError("arguments must be a JSON object")
    props: dict[str, Any] = schema.get("properties", {})
    required: list[str] = schema.get("required", [])
    problems: list[str] = []
    out: dict[str, Any] = {}
    for key, val in value.items():
        spec = props.get(key)
        if spec is None:
            out[key] = val  # unknown keys pass through unvalidated (tools may accept aliases)
            continue
        if val is None:
            if _takes_null(spec):
                out[key] = None  # "assignee": null clears it; leaving it out would not
            elif key in required:
                problems.append(f"'{key}' must not be null")
            continue
        coerced, ok = _coerce(val, spec)
        if not ok:
            problems.append(f"'{key}' must be {spec.get('type')}, got {type(val).__name__}")
            continue
        if "enum" in spec and coerced not in spec["enum"]:
            problems.append(f"'{key}' must be one of {spec['enum']}")
            continue
        out[key] = coerced
    for key in required:
        if key not in out and not any(p.startswith(f"'{key}'") for p in problems):
            problems.append(f"missing required '{key}'")
    if problems:
        raise ToolArgsError("invalid arguments: " + "; ".join(problems))
    return out


def _takes_null(spec: dict[str, Any]) -> bool:
    kind = spec.get("type")
    if kind == "null" or (isinstance(kind, list) and "null" in kind) or spec.get("nullable"):
        return True
    choices = [*(spec.get("anyOf") or []), *(spec.get("oneOf") or [])]
    return any(isinstance(choice, dict) and _takes_null(choice) for choice in choices)


def _coerce(val: Any, spec: dict[str, Any]) -> tuple[Any, bool]:
    kind = spec.get("type")
    if kind is None:
        return val, True
    expected = _JSON_TYPES.get(kind) if isinstance(kind, str) else None
    if expected is None:
        return val, True
    if kind in ("integer", "number") and isinstance(val, bool):
        return val, False
    if isinstance(val, expected):
        return val, True
    if kind == "integer" and isinstance(val, float) and val.is_integer():
        return int(val), True
    if isinstance(val, str):
        text = val.strip()
        if kind == "integer":
            try:
                return int(text), True
            except ValueError:
                return val, False
        if kind == "number":
            try:
                return float(text), True
            except ValueError:
                return val, False
        if kind == "boolean" and text.lower() in ("true", "false"):
            return text.lower() == "true", True
        if kind in ("array", "object"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return val, False
            return (parsed, True) if isinstance(parsed, expected) else (val, False)
    return val, False


def split_keys(combo: str) -> tuple[list[str], str]:
    """The modifiers and the key of "Enter", "Control+S", "+" or "Control++"."""
    combo = combo.replace(" ", "") or combo
    if combo.endswith("+"):
        return [part for part in combo[:-1].split("+") if part], "+"
    *mods, key = [part for part in combo.split("+") if part] or [""]
    return mods, key
