"""The end of a turn: what is stopped and saved, and the event that says how it went."""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path
from typing import TYPE_CHECKING

from karox6.core import events as ev
from karox6.core.snapshot import write_snapshot
from karox6.core.turn import Turn

if TYPE_CHECKING:
    from karox6.core.session import Session


class TurnEnd:
    def __init__(self, session: Session) -> None:
        self.session = session

    async def finish(self, turn: Turn) -> None:
        session = self.session
        session.requests.cool_down()
        await session.review.end()
        if not session.config.chat:  # in a chat a dev server goes on between the turns
            with contextlib.suppress(Exception):
                await session.close()
        if session.snapshotting is not None:  # nothing was changed: the next turn takes it
            await session.snapshotting.cancel()
            session.snapshotting = session.loop.broad_runs = None
        if session.original is not None and not (session.later and session.later.running):
            session.original.drop_tree()
        files_changed: list[str] = []
        with contextlib.suppress(Exception):
            files_changed = await asyncio.to_thread(session.files.changed_files)
        if session.config.snapshot_on_finish:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    write_snapshot,
                    session.store.dir,
                    session.workspace,
                    files_changed,
                    step=turn.steps,
                    status=turn.status,
                )
        run_files: list[str] | None = None
        with contextlib.suppress(Exception):
            now_files = await asyncio.to_thread(self.file_stamps, files_changed)
            run_files = [p for p, at in now_files.items() if turn.start_files.get(p, ...) != at]
        usage, priced = session.usage.to_dict(), bool(session.config.price)
        finished = ev.RunFinished(
            status=turn.status,
            reason=turn.reason,
            final_text=turn.final_text or turn.first_answer,
            steps=turn.steps,
            elapsed_s=round(time.monotonic() - turn.started, 2),
            usage=usage,
            cost_usd=round(session.cost_usd, 6) if priced else None,
            files_changed=files_changed,
            session_id=session.session_id,
            run_usage={k: v - turn.start_usage.get(k, 0) for k, v in usage.items()},
            run_cost_usd=round(session.cost_usd - turn.start_cost, 6) if priced else None,
            run_files=run_files,
        )
        with contextlib.suppress(Exception):
            session.store.append("event", event=finished.to_dict())
        turn.emit(finished)

    def file_stamps(self, paths: list[str] | None) -> dict[str, tuple[int, int] | None]:
        """(mtime, size) of each changed file (``None``: gone), to tell which of them
        this run changed: the session's list grows over every run."""
        if paths is None:
            paths = self.session.files.changed_files()
        out: dict[str, tuple[int, int] | None] = {}
        for raw in paths:
            path = Path(raw) if Path(raw).is_absolute() else self.session.workspace / raw
            try:
                st = path.stat()
                out[raw] = (st.st_mtime_ns, st.st_size)
            except OSError:
                out[raw] = None
        return out
