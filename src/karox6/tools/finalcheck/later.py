"""In a chat nobody should wait minutes for the last of the related tests.

When the new tests have shown the change and nothing failed for ``PATIENCE_S``, the model is
told so and answers the user; the check goes on beside the chat, and the chat comes back to it
when it did not pass. What a shortened check missed in the trials (D-031) is found here."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from karox6.tools.broadrun import code_state

if TYPE_CHECKING:
    from karox6.tools.base import ToolContext, ToolResult
    from karox6.tools.finalcheck.check import Check

PATIENCE_S = 45.0
POLL_S = 5.0  # between two looks at the results after that


@dataclass(slots=True)
class Later:
    """One per session of a chat that can start a turn by itself."""

    hand_over: Callable[[asyncio.Task[ToolResult]], None]
    patient: bool = False  # wait for the end: in the turn that repairs what a check found
    rest: asyncio.Task[ToolResult] | None = None  # None again once it is out of date
    found: str = ""  # the report of a check that did not pass, until a turn takes it
    told: str = ""  # the last one a turn took
    _ask: tuple[Callable[[ToolContext], Check], list[str], list[str]] | None = None
    _check: Check | None = None
    _ctx: ToolContext | None = None
    _code: object = None  # the code being checked

    @property
    def running(self) -> bool:
        return self.rest is not None and not self.rest.done()

    @property
    def gone(self) -> bool:
        """Are the tests it was asked to run no longer there?"""
        return self._check is not None and self._check.gone

    def stop(self) -> None:
        self.found = ""
        if self.rest is not None:
            self.rest.cancel()
            self.rest = None

    async def still_true(self) -> bool:
        """Is the code the one that was checked?"""
        return (
            self._ctx is not None and await asyncio.to_thread(code_state, self._ctx) == self._code
        )

    async def _start(self, ctx: ToolContext) -> tuple[Check, asyncio.Task[ToolResult]]:
        assert self._ask is not None
        make, new, related = self._ask
        self._check = check = make(ctx)
        check.runner.first = new  # in `tests` the slow ones may come before them
        self._ctx = ctx
        self._code = await asyncio.to_thread(code_state, self._ctx)
        return check, asyncio.ensure_future(check.run(new, related))

    async def again(self) -> asyncio.Task[ToolResult]:
        """The same check of the code as it is now."""
        assert self._ctx is not None
        # the time limit was that of a turn long over
        _, self.rest = await self._start(replace(self._ctx, deadline=None))
        return self.rest

    async def run(
        self,
        ctx: ToolContext,
        make: Callable[[ToolContext], Check],
        new: list[str],
        related: list[str],
    ) -> ToolResult:
        self.stop()  # an earlier check, of older code
        until = time.monotonic() + PATIENCE_S
        self._ask = make, new, related
        check, rest = await self._start(ctx)
        try:
            while True:
                wait = max(POLL_S, until - time.monotonic())
                await asyncio.wait({rest}, timeout=wait)
                good = None if rest.done() or self.patient else await check.so_far()
                if rest.done():
                    return rest.result()
                if good is not None:
                    break
        except BaseException:
            rest.cancel()
            await asyncio.gather(rest, return_exceptions=True)
            raise
        self.rest = rest
        self.hand_over(rest)
        return good
