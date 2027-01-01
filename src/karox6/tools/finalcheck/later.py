"""In a chat nobody should wait minutes for the last of the related tests.

When the new tests have shown the change and nothing failed for ``PATIENCE_S``, the model is
told so and answers the user; the check goes on beside the chat, and the chat comes back to it
when it did not pass. What a shortened check missed in the trials (D-031) is found here."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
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
    _rest: asyncio.Task[ToolResult] | None = None
    _ctx: ToolContext | None = None
    _code: object = None  # the code being checked

    @property
    def running(self) -> bool:
        return self._rest is not None and not self._rest.done()

    def stop(self) -> None:
        if self._rest is not None:
            self._rest.cancel()

    async def still_true(self) -> bool:
        """Is the code the one that was checked?"""
        return (
            self._ctx is not None and await asyncio.to_thread(code_state, self._ctx) == self._code
        )

    async def run(self, check: Check, new: list[str], related: list[str]) -> ToolResult:
        self.stop()  # an earlier check, of older code
        ctx = check.runner.ctx
        check.runner.first = new  # in `tests` the slow ones may come before them
        until = time.monotonic() + PATIENCE_S
        code = await asyncio.to_thread(code_state, ctx)
        rest = asyncio.ensure_future(check.run(new, related))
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
        self._rest, self._ctx, self._code = rest, ctx, code
        self.hand_over(rest)
        return good
