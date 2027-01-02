"""One turn of the conversation: its state, its limits and what the model is told when a reply
was cut off or empty."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from karox6.core import events as ev
from karox6.core.loopguard import ProgressGuard
from karox6.core.messages import Message
from karox6.core.workspace_state import WorkspaceMonitor
from karox6.providers.base import ProviderError
from karox6.tools.base import ToolContext

TRUNCATION_NOTICE = (
    "Your previous response was cut off at the output token limit before it was complete. "
    "Continue from where it stopped. Keep each response shorter: split large file contents "
    "into several smaller write or edit calls."
)


# The whole output limit went to reasoning: nothing was said and no tool was called. The
# model cannot know that (it only sees its own thoughts end), and "write shorter" misleads
# it: tell it what happened and that the analysis is to be used, not started again. In
# gtrio2 (replies capped at 8192 tokens) such steps held half of KaroX's reasoning tokens.
THINKING_CUT_NOTICE = (
    "Your previous reply was cut off at the output token limit while you were still "
    "thinking: no answer and no tool call reached me. Do not start the analysis over. Use "
    "what you have already worked out, decide on the next single action, and take it now "
    "with a tool call (or give your answer). Keep your thinking for this step brief."
)


# The same with the call just begun (haiku-pages1: three of four cuts, 60 characters of a
# write after 64,000 tokens). "Split the file" made the model write a page that fits a
# reply in six pieces.
BARELY_BEGUN_NOTICE = (
    "Your previous response was cut off at the output token limit: nearly all of it went to "
    "thinking, and what you were writing had only begun. Do not start the analysis over. Use "
    "what you have already worked out and write it now, whole: this response has the full "
    "limit again, so a file does not need to be split."
)


ROOMY_REPLY = 20_000  # output tokens: a limit this high holds a whole file


# An empty reply (reasoning only, no text and no tool call) repeats when the same request
# is sent again: some providers cache identical requests and replay the empty answer
# (gtrio2: 11 of 24 KaroX runs died this way on Dahl while the retries came back in ~1 s
# with the same tokens). The notice changes the request and tells the model what is missing.
EMPTY_REPLY_NOTICE = (
    "Your previous reply was empty: no text and no tool call reached me. Continue the task "
    "now: call the next tool you need, or give your final answer if you are done."
)


MAX_EMPTY_REPLIES = 3  # per run; after that the run ends with the provider's error


MAX_RECOVERIES = 3  # refusals the session fixes and resends, per step


MAX_SERVER_SHRINKS = 2  # per run: requests cut down after a server error on every retry


@dataclass
class Turn:
    """One user turn under way: what its steps count and how it ends."""

    ctx: ToolContext
    emit: Callable[[ev.Event], None]
    started: float
    start_usage: dict[str, int]
    start_cost: float
    start_files: dict[str, tuple[int, int] | None] = field(default_factory=dict)
    monitor: WorkspaceMonitor | None = None
    guard: ProgressGuard | None = None
    steps: int = 0
    truncations: int = 0
    empties: int = 0  # empty replies answered with EMPTY_REPLY_NOTICE
    shrinks: int = 0  # requests made smaller after a server error that kept coming back
    stop_blocks: int = 0  # times a Stop hook sent the model back to work
    status: str = "completed"
    reason: str = ""
    final_text: str = ""
    first_answer: str = ""  # before a review sent the model back: kept if no other follows

    def end(self, status: str, reason: str) -> bool:
        self.status, self.reason = status, reason
        return False

    def may_ask_again(self, exc: ProviderError) -> bool:
        return exc.code == "empty_response" and self.empties < MAX_EMPTY_REPLIES


def user_turns(messages: list[Message]) -> list[Message]:
    """The user's own messages (not harness notices or checkpoints)."""
    return [m for m in messages if m.role == "user" and not m.meta.get("kind")]


def command_text(arguments: str) -> str:
    """A shell call's command (with its workdir); empty when the arguments are invalid."""
    try:
        data = json.loads(arguments or "{}")
    except (ValueError, TypeError):
        return ""
    if not isinstance(data, dict) or not isinstance(data.get("command"), str):
        return ""
    command: str = data["command"]
    workdir = data.get("workdir")
    return f"cd {workdir}; {command}" if isinstance(workdir, str) and workdir else command


PAGE_TOOLS = ("browser", "page_screenshot")


class CallTiming:
    """Timing of one model call across its retries (monotonic clock)."""

    __slots__ = ("attempt_start", "first_delta", "retries", "start")

    def __init__(self) -> None:
        self.start = self.attempt_start = time.monotonic()
        self.first_delta: float | None = None
        self.retries = 0

    def delta(self) -> None:
        if self.first_delta is None:
            self.first_delta = time.monotonic()

    def retry(self, delay: float) -> None:
        # The next attempt starts after the wait; deltas of the failed one do not count.
        self.retries += 1
        self.attempt_start = time.monotonic() + delay
        self.first_delta = None

    def done(self) -> dict[str, Any]:
        end = time.monotonic()
        return {
            "latency_s": round(end - self.attempt_start, 2),
            "ttft_s": (
                round(self.first_delta - self.attempt_start, 2)
                if self.first_delta is not None
                else None
            ),
            "total_s": round(end - self.start, 2),
            "retries": self.retries,
        }
