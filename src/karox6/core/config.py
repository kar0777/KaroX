"""Configuration shared by the agent loop and its entry points."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from karox6.core.messages import Price
from karox6.providers.base import RetryPolicy
from karox6.settings import default_home

# The user's decision (2026-11-17, again 2026-12-30). A conversation is shortened at 80% of it;
# doing so at 200k costs 10-16% less, but what that does to the work was never measured.
CONTEXT_LIMIT = 400_000


@dataclass(slots=True)
class SessionConfig:
    model: str
    provider_name: str = "openai-chat"
    workspace: Path = field(default_factory=Path.cwd)
    home: Path = field(default_factory=default_home)
    max_steps: int | None = None
    max_seconds: float | None = None
    max_cost_usd: float | None = None
    max_output_tokens: int | None = None
    context_window: int | None = None  # what the served model accepts (None: unknown)
    context_limit: int = CONTEXT_LIMIT  # the user's working budget; the smaller of the two counts
    compact_at_tokens: int | None = None  # default: derived from the effective window
    temperature: float | None = None
    reasoning_effort: str | None = None
    effort_chosen: bool = True  # False: KaroX's default for this model, not the user's choice
    model_efforts: dict[str, tuple[str, ...]] = field(default_factory=dict)
    price: Price | None = None
    apply_patch: bool = False
    # all | turn | none. DeepSeek, GLM and Kimi ask for the thinking of every earlier turn;
    # taking it out also changes the history, so the cache of the last turn was lost.
    replay_reasoning: str = "all"
    loop_hard_stop: int = 20
    snapshot_on_finish: bool = True  # copy changed files to submissions/NN (grading)
    max_parallel: int = 10
    stream_deltas: bool = False
    extra_body: dict[str, Any] = field(default_factory=dict)
    system_prompt: str | None = None  # replaces the base prompt (environment is still added)
    system_append: str | None = None  # appended after the base prompt (A/B variants, users)
    subagents: bool = False  # offer the `agent` tool (M5, off until it wins an A/B)
    chat: bool = False  # the user is there: answers, questions, their language
    skills: bool = False  # list installed skills and offer the `skill` tool (CLI: on)
    hooks: bool = False  # run the user's and plugins' hooks (karox6.hooks; CLI: on)
    final_check: bool = False  # offer final_check: the last verification in one call (CLI: on)
    fresh_read: bool = False  # a fresh read of newly built files before finishing (A/B)
    fresh_look: bool = False  # the same with pictures of a newly built page (A/B)
    fresh_early: bool = False  # both as soon as the agent begins to test, not at the end (A/B)
    page_tests: bool = False  # the browser tool runs a file of page tests again and again (A/B)
    head_start: bool = False  # the files a task is about, told with its first message (A/B)
    progress_guard: bool = True  # wrap-up notice after prolonged steps without progress
    retry: RetryPolicy = field(default_factory=RetryPolicy)

    def effective_window(self, learned: int | None = None) -> int:
        """Tokens the conversation may use: the user's limit, capped by the model's window
        when it is known and by what a context-window error taught the session."""
        known = [v for v in (self.context_window, self.context_limit, learned) if v]
        return min(known) if known else CONTEXT_LIMIT

    def compaction_threshold(self, learned: int | None = None) -> int:
        window = self.effective_window(learned)
        reserve = (self.max_output_tokens or 32_000) + 16_000
        # A small window (local models) still compacts below its size.
        fits = max(int(min(window * 0.8, window - reserve)), min(8_000, window // 2))
        return min(self.compact_at_tokens or fits, fits)
