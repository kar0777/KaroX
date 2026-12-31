"""Repeat-call guard and no-progress wrap-up guard.

Repeat-call guard is a port of DSH's repeat-tool-reminder (MIT, see THIRD_PARTY_NOTICES.md):
a run of consecutive identical calls (same tool, same canonical arguments) gets an advisory
reminder at 3, 5 and 8 repeats. KaroX adds one hard stop (default 20) so a stuck model
cannot burn the whole budget.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

FIRST_REMINDER = (
    "You are repeating the exact same tool call with identical arguments. Carefully analyze the "
    "previous result before calling again: if the task is not complete, try a different approach "
    "or different arguments instead of repeating the call."
)
REPEAT_REMINDER = (
    "Repeated tool call detected:\n- tool: {tool}\n- consecutive_calls: {count}\n"
    "- arguments: {arguments}\nThe repeated calls are not making progress. Do not call this tool "
    "with these exact arguments again. Inspect the latest result and choose a different action, "
    "different arguments, or finish the task if enough evidence has been gathered."
)
PREVIEW_CHARS = 500


def canonical_arguments(raw: str) -> str:
    try:
        value: Any = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return raw.strip()
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


@dataclass(slots=True)
class LoopGuard:
    thresholds: tuple[int, ...] = (3, 5, 8)
    hard_stop: int = 20
    _key: tuple[str, str] | None = None
    _count: int = 0
    _pending: list[str] = field(default_factory=list)

    def observe_step(self, calls: list[tuple[str, str]]) -> bool:
        """Record the calls of one reply. Several different ones count as one call, so that
        a reply repeated as a whole is noticed too."""
        same = [(name, canonical_arguments(raw)) for name, raw in calls]
        if len(set(same)) > 1:
            names = " + ".join(name for name, _ in same)
            return self.observe(names, " ".join(arguments for _, arguments in same))
        return any([self.observe(name, raw) for name, raw in calls])

    def observe(self, tool: str, raw_arguments: str) -> bool:
        """Record one executed call. Returns True when the hard stop is reached."""
        canonical = canonical_arguments(raw_arguments)
        key = (tool, canonical)
        if key == self._key:
            self._count += 1
        else:
            self._key, self._count = key, 1
        if self._count == self.thresholds[0]:
            self._pending.append(FIRST_REMINDER)
        elif self._count in self.thresholds[1:]:
            preview = canonical
            if len(preview) > PREVIEW_CHARS:
                extra = len(preview) - PREVIEW_CHARS
                preview = preview[:PREVIEW_CHARS] + f"… (+{extra} more chars)"
            self._pending.append(
                REPEAT_REMINDER.format(tool=tool, count=self._count, arguments=preview)
            )
        return self.hard_stop > 0 and self._count >= self.hard_stop

    def take_reminders(self) -> list[str]:
        out, self._pending = self._pending, []
        return out

    def reset(self) -> None:
        self._key, self._count = None, 0
        self._pending.clear()


NO_PROGRESS_NOTICE = (
    "Stop exploring and commit to the best conclusion supported by the evidence you "
    "already have. Make a change only if the user's task asks for changes; for a read-only "
    "or analysis task, change nothing. Run verification if it is relevant, then finish with "
    "a short summary of what is resolved and what remains unresolved."
)


# Programs that only look at files or filter text. A shell step counts as exploration when
# every program of its pipeline is one of these and nothing is written.


_EXPLORATION_TOKEN_CEILING_MULTIPLIER = 4


@dataclass(slots=True)
class ProgressGuard:
    """Detect prolonged stalls (no workspace diff change and no exploration through a
    first-time file read or new successful shell command) and emit a single wrap-up notice.
    The normal token branch applies the same stall test to runs that burn excessive output
    tokens; a much higher token ceiling fires even while exploration continues."""

    min_step: int = 12
    stall_steps: int = 10
    token_threshold: int = 60_000
    token_no_diff_steps: int = 8
    _last_hash: str | None = None
    _last_read_count: int = 0
    _no_diff: int = 0
    _no_progress: int = 0
    _tokens_at_last_diff: int = 0
    _fired: bool = False
    _seen_commands: set[str] = field(default_factory=set)
    _new_commands: int = 0

    def reset(
        self, initial_hash: str, initial_read_count: int = 0, initial_output_tokens: int = 0
    ) -> None:
        self._last_hash = initial_hash
        self._last_read_count = initial_read_count
        self._no_diff = 0
        self._no_progress = 0
        self._tokens_at_last_diff = initial_output_tokens
        self._fired = False
        self._seen_commands = set()
        self._new_commands = 0

    def note_command(self, command: str, *, success: bool = True) -> None:
        """Record a successful shell command; one not run before counts as progress (agents
        that read and search through the shell explore with new commands, not the read tool).
        Failed commands are not remembered: when one later succeeds, it is new evidence."""
        if not success:
            return
        normalized = " ".join(command.split())
        key = hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()
        if normalized and key not in self._seen_commands:
            self._seen_commands.add(key)
            self._new_commands += 1

    def observe(
        self, step: int, diff_hash: str, read_count: int, cumulative_output_tokens: int
    ) -> str | None:
        """Record one completed step. Returns ``NO_PROGRESS_NOTICE`` at most once per run."""
        if self._fired:
            return None
        diff_changed = self._last_hash is not None and diff_hash != self._last_hash
        new_file_read = read_count > self._last_read_count or self._new_commands > 0
        self._new_commands = 0
        self._last_hash = diff_hash
        self._last_read_count = read_count
        if diff_changed:
            self._no_diff = 0
            self._tokens_at_last_diff = cumulative_output_tokens
        else:
            self._no_diff += 1
        if diff_changed or new_file_read:
            self._no_progress = 0
        else:
            self._no_progress += 1
        tokens_since_diff = cumulative_output_tokens - self._tokens_at_last_diff
        stalled = step >= self.min_step and self._no_progress >= self.stall_steps
        over_tokens = (
            step >= self.min_step
            and tokens_since_diff > self.token_threshold
            and self._no_diff >= self.token_no_diff_steps
            and self._no_progress >= self.token_no_diff_steps
        )
        over_ceiling = (
            tokens_since_diff > self.token_threshold * _EXPLORATION_TOKEN_CEILING_MULTIPLIER
        )
        if stalled or over_tokens or over_ceiling:
            self._fired = True
            return NO_PROGRESS_NOTICE
        return None
