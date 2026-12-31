"""How full the conversation is, and what is done when it outgrows the model: old tool results
are cut, then the past is summarised."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from karox6.context.compaction import (
    COMPACTION_INSTRUCTION,
    checkpoint_message,
    estimate_tokens,
    prune_tool_results,
    split_for_summary,
)
from karox6.core import events as ev
from karox6.core.messages import Message
from karox6.core.turn import MAX_RECOVERIES, CallTiming, user_turns
from karox6.providers.base import ModelRequest, ProviderError
from karox6.providers.retry import UNAVAILABLE_STATUSES, complete_with_retry

if TYPE_CHECKING:
    from karox6.core.session import Session


class Compactor:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.input_tokens = 0
        self.cached_tokens = 0  # of the last request that measured the context
        self.chars_since = 0
        self.learned_window: int | None = None  # from a context-window error
        self.still_big = 0  # tokens left by a compaction that could not get under the threshold

    def cache_active(self) -> bool:
        """The provider served most of the last request from its prompt cache."""
        return bool(self.input_tokens) and (self.cached_tokens * 2 >= self.input_tokens)

    async def keep_below_threshold(self, emit: Callable[[ev.Event], None]) -> None:
        threshold = self.threshold()
        before = self.session.context_tokens()
        if before < max(threshold, self.still_big * 1.2):
            return
        self.still_big = 0
        await self._run(before, threshold, emit)
        after = self.session.context_tokens()
        if after >= threshold:
            # What must stay (a very long task message) is over the threshold by itself:
            # the next checkpoint waits until there is something new to shorten.
            self.still_big = after

    async def _run(self, before: int, threshold: int, emit: Callable[[ev.Event], None]) -> None:
        # Cutting the middle out of old tool results costs no model call, but it rewrites
        # early messages, so a provider with a prompt cache reads the whole conversation
        # again at the full price (measured: 0-6k of 250-300k tokens cached on the call
        # after a prune) and, in 11 of 16 recorded runs, the summary followed a few steps
        # later anyway. With a live cache the checkpoint comes first: its request reuses
        # the cached conversation, and the context restarts small. Without one (local
        # models) pruning stays the free first step.
        cached = self.cache_active()
        if not cached:
            before = self.prune(before, emit)
            if before < threshold:
                return
        try:
            summarized = await self.summarize(before, emit)
        except ProviderError as exc:
            # Even the summary request is too big for the model: shrink without it.
            if exc.code != "context_window":
                raise
            await self.recover_overflow(emit)
            return
        out_of_time = (
            self.session.deadline is not None and time.monotonic() >= self.session.deadline
        )
        if not summarized and cached and not out_of_time:
            before = self.prune(before, emit)
            if before < threshold:
                return
        if not summarized and not out_of_time:
            # No usable checkpoint (e.g. the model spent its output on reasoning twice):
            # shrink without the model, or every next step would pay for two more tries.
            await self.drop_head(before, emit)

    def shrink_for_server(self, exc: ProviderError, emit: Callable[[ev.Event], None]) -> bool:
        """A server error that came back on every retry while the server is not down (a
        plain 5xx, not "unavailable", which is waited out): it fails on this request, and
        the same request cannot do better. In devt2b one request got HTTP 500 thirty times
        in 150 s while every other request on the key went through, and the run ended
        after two steps. Cut the middle out of every big tool result, the newest included
        (their spill files keep the whole text), so the caller can ask once more with a
        different, smaller request. False when there is nothing to cut."""
        if exc.code != "server" or exc.status in UNAVAILABLE_STATUSES:
            return False
        before = self.session.context_tokens()
        return self.prune(before, emit, keep_last=0) < before

    def prune(self, before: int, emit: Callable[[ev.Event], None], *, keep_last: int = 6) -> int:
        """Cut old tool results; the tokens then used (``before`` when nothing was cut)."""
        session = self.session
        removed = prune_tool_results(session.messages, keep_last)
        if not removed:
            return before
        after = max(before - int(removed / 3.5), 0)
        self.input_tokens, self.chars_since = after, 0
        session.store.reset(session.messages)
        emit(ev.Compacted(mode="prune", tokens_before=before, tokens_after=after))
        return after

    def threshold(self) -> int:
        session = self.session
        limit = session.config.compaction_threshold(session.window_hint())
        step = session.model().price_step
        if step and session.config.compact_at_tokens is None:
            # Room for what one turn adds (at most 11k tokens in the recorded long sessions).
            limit = min(limit, int(step * 0.9))
        return limit

    async def recover_overflow(self, emit: Callable[[ev.Event], None]) -> bool:
        """After a context-window error: learn the smaller window, prune every big tool
        result, then summarize; if no summary can be made, keep the task, a checkpoint of
        the changed files and the recent tail. True when the conversation got smaller."""
        session = self.session
        before = estimate_tokens(session.messages, session.system_prompt)
        sent = max(session.context_tokens(), before)
        # The provider refused about ``sent`` tokens: for this session stay well below
        # that (the configured window is left as it is).
        learned = max(int(sent * 0.85), 2_000)
        if self.learned_window is None or learned < self.learned_window:
            self.learned_window = learned
        pruned = self.prune(before, emit, keep_last=0) < before
        summarized = False
        try:
            # The head itself must fit in one request: summarize at most half of it.
            summarized = await self.summarize(
                estimate_tokens(session.messages, session.system_prompt),
                emit,
                head_budget=min(session.config.effective_window(session.window_hint()), sent) // 2,
            )
        except ProviderError as exc:
            if exc.code != "context_window":
                raise
        dropped = False if summarized else await self.drop_head(before, emit)
        after = estimate_tokens(session.messages, session.system_prompt)
        self.input_tokens, self.chars_since = after, 0
        # Retry when anything was cut; the retry itself shows whether it now fits.
        return pruned or summarized or dropped

    def _replace_history(self, messages: list[Message]) -> int:
        """Go on with a shortened conversation; its size in tokens (estimated)."""
        session = self.session
        session.messages = messages
        session.store.reset(messages)
        size = estimate_tokens(messages, session.system_prompt)
        self.input_tokens, self.chars_since = size, 0
        return size

    async def drop_head(
        self, before: int, emit: Callable[[ev.Event], None], *, retain_tokens: int | None = None
    ) -> bool:
        """Model-free fallback: keep the task message, a checkpoint and the recent tail."""
        session = self.session
        retain = int(self.threshold() * 0.2) if retain_tokens is None else retain_tokens
        first_user = next((m for m in session.messages if m.role == "user"), None)
        head, tail = split_for_summary(session.messages, retain)
        if len(user_turns(head)) == len(head):
            return False  # the user's own messages are kept as they are: nothing would go
        files = await asyncio.to_thread(session.files.changed_files)
        note = (
            "(No summary: the earlier part of the conversation no longer fit in the model's "
            "context window and was dropped. Re-read any file you need.)"
        )
        rebuilt = [m for m in user_turns(head) if m not in tail]
        if first_user is not None and first_user not in tail and first_user not in rebuilt:
            rebuilt.insert(0, first_user)
        after = self._replace_history([*rebuilt, checkpoint_message(note, files), *tail])
        emit(ev.Compacted(mode="drop", tokens_before=before, tokens_after=after))
        return True

    async def _summary_call(
        self, request: ModelRequest, emit: Callable[[ev.Event], None]
    ) -> str | None:
        """The checkpoint text ("" when the model gave none); None when out of time."""
        session = self.session
        timing = CallTiming()

        def on_retry(_attempt: int, delay: float, exc: ProviderError) -> None:
            timing.retry(delay)
            session.requests.account_failed(0, exc, emit)

        call = complete_with_retry(
            session.provider,
            request,
            lambda _delta: timing.delta(),
            session.config.retry,
            on_retry=on_retry,
        )
        # The run's time limit bounds compaction too (its retries included); on timeout
        # the history stays as it is and the main loop reports the limit.
        remaining = None
        if session.deadline is not None:
            remaining = max(session.deadline - time.monotonic(), 1.0)
        try:
            response = await asyncio.wait_for(call, remaining)
        except TimeoutError:
            return None
        except ProviderError as exc:
            session.requests.account_failed(0, exc, emit)
            if exc.code != "empty_response":
                raise
            return ""  # no checkpoint, but no reason to end the run: the caller goes on without
        session.requests.account(0, response, emit, measures_context=False, timing=timing)
        if response.message.tool_calls or response.finish_reason in ("length", "content_filter"):
            # A preamble before a tool call ("let me check the file") or a summary cut at
            # the token limit is not a checkpoint; replacing the history with it would
            # lose the work it was meant to keep.
            return ""
        return response.message.content.strip()

    async def summarize(
        self,
        before: int,
        emit: Callable[[ev.Event], None],
        head_budget: int | None = None,
        retain_tokens: int | None = None,
        keep: str = "",
    ) -> bool:
        """Replace the older history with a model-written checkpoint; True on success."""
        session = self.session
        began = time.monotonic()
        retain = int(self.threshold() * 0.2) if retain_tokens is None else retain_tokens
        first_user = next((m for m in session.messages if m.role == "user"), None)
        head, tail = split_for_summary(session.messages, retain)
        if len(user_turns(head)) == len(head):
            return False  # the user's own messages are kept as they are: nothing would go
        # The user's own messages in the head are kept verbatim beside the checkpoint: a
        # later requirement ("keep the public API") must not depend on the summary.
        cut = [m for m in user_turns(head) if m is not first_user]
        if head_budget is not None:
            head = self._fit_head(head, head_budget)
            if not head:
                return False
        summary = await self._request_summary(head, keep, emit)
        if not summary:
            return False
        files = await asyncio.to_thread(session.files.changed_files)
        task = [first_user] if first_user is not None and first_user not in tail else []
        after = self._replace_history([*task, *cut, checkpoint_message(summary, files), *tail])
        emit(
            ev.Compacted(
                mode="summary",
                tokens_before=before,
                tokens_after=after,
                duration_s=round(time.monotonic() - began, 2),
            )
        )
        return True

    def _fit_head(self, head: list[Message], head_budget: int) -> list[Message]:
        session = self.session
        # Keep the newest part of the head that fits; older tool work is lost, but the
        # user's own messages are kept as they are and the checkpoint lists the changed
        # files.
        while len(head) > 1 and estimate_tokens(head, session.system_prompt) > head_budget:
            head = head[max(len(head) // 4, 1) :]
            while head and head[0].role == "tool":
                head = head[1:]
        if not head:
            return []
        if head[0].role != "user":  # Claude and Gemini take no conversation begun by a reply
            left_out = "[The beginning of the conversation was left out: it did not fit.]"
            head = [Message("user", left_out, meta={"kind": "left_out"}), *head]
        return head

    async def _request_summary(
        self, head: list[Message], keep: str, emit: Callable[[ev.Event], None]
    ) -> str | None:
        session = self.session
        request = session.requests.build()
        # The instruction is marked as a harness message, not a new user turn: reasoning
        # is then replayed exactly as in the step before, so the request is the cached
        # conversation plus one message (as a "turn" it dropped all reasoning, the prefix
        # changed and the whole head was billed at the full price).
        wanted = COMPACTION_INSTRUCTION
        if keep.strip():
            wanted += (
                "\n\nThe user asks that the checkpoint keeps this in full detail, whatever else is "
                f"shortened: {keep.strip()}"
            )
        ask = Message("user", wanted, meta={"kind": "compaction_request"})
        # Tool schemas stay in the first try so the cached prefix is reused; a model that
        # answers with a tool call instead of text gets one retry without tools.
        for recovery in range(MAX_RECOVERIES + 1):
            # The same pictures rule as every step.
            request.messages = session.requests.wire([*head, ask])
            try:
                summary = await self._summary_call(request, emit)
                break
            except ProviderError as exc:
                if recovery == MAX_RECOVERIES or not (
                    session.pictures.too_many(exc, emit)
                    or session.pictures.refused(exc, emit)
                    or session.pictures.unsupported(exc, emit)
                ):
                    raise
        if summary is None or summary:
            return summary
        most = session.config.max_cost_usd
        if most is not None and session.config.price and session.cost_usd >= most:
            return None  # the first try used up the budget
        return await self._summary_call(replace(request, tools=[]), emit)

    async def compact(
        self, emit: Callable[[ev.Event], None] | None = None, *, keep: str = ""
    ) -> list[ev.Event]:
        """Compact the conversation history on demand (the same steps as the automatic
        compaction: a model-written checkpoint, old tool output cut, the head dropped).
        ``keep``: what the user wants the checkpoint to hold in any case."""
        session = self.session
        events: list[ev.Event] = []

        def record(event: ev.Event) -> None:
            events.append(event)
            if emit is not None:
                emit(event)

        if len(session.messages) < 3:
            return events
        session._close_dangling_calls()
        before = session.context_tokens()
        cached = self.cache_active()
        if not cached:
            before = self.prune(before, record)
        pruned = bool(events)
        msg_tokens = estimate_tokens(session.messages)
        retain = min(int(self.threshold() * 0.2), max(msg_tokens // 4, 1))
        # An explicit compaction has its own time budget after the previous turn ended.
        previous_deadline = session.deadline
        session.deadline = (
            time.monotonic() + session.config.max_seconds
            if session.config.max_seconds is not None
            else None
        )
        try:
            summarized = await self.summarize(before, record, retain_tokens=retain, keep=keep)
            out_of_time = session.deadline is not None and time.monotonic() >= session.deadline
            if not summarized and cached:
                pruned = self.prune(before, record) < before
            if not summarized and not pruned and not out_of_time:
                await self.drop_head(before, record, retain_tokens=retain)
        finally:
            session.deadline = previous_deadline
        return events

    def forget_size(self) -> None:
        """The conversation is another one now: its size is estimated until the next reply."""
        self.input_tokens = self.cached_tokens = 0
        self.chars_since = 0
