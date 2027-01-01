"""What ``/undo`` and ``/redo`` need: every turn of the chat with the files before and after it."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from karox6.chat_checks import REPAIR
from karox6.core.digest import clip
from karox6.tui_text import plain_text

if TYPE_CHECKING:
    from karox6.core.checkpoint import Checkpoints
    from karox6.core.messages import Message
    from karox6.tui import ChatApp

UNDO_DEPTH = 50  # turns /undo can step back through
SNAPSHOT_WAIT_S = 5.0  # a turn waits this long for its "before" snapshot, then starts
SNAPSHOT_CHANGE_WAIT_S = 30.0  # and its first change of a file this long for the same
SNAPSHOT_AFTER_WAIT_S = 3.0  # and this long, when it ends, for the snapshot of its result


@dataclass(slots=True)
class TurnRecord:
    """One finished turn, as /undo needs it."""

    prompt: str
    anchor: Any  # the conversation's last message before the turn (None: it was empty)
    # workspace snapshots, taken in the background (None: not recorded)
    before: asyncio.Future[str | None] | None
    after: asyncio.Future[str | None] | None
    session_id: str


class TurnHistory:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat
        self._checkpoints: Checkpoints | None = None
        self._turns: list[TurnRecord] = []  # what /undo can take back, oldest first
        self._undone: list[tuple[TurnRecord, list[Message]]] = []  # what /redo can put back
        # the workspace before this session's work
        self.first_snapshot: asyncio.Future[str | None] | None = None

    def abort(self) -> None:
        """A snapshot still being taken must not delay the exit."""
        if self._checkpoints is not None:
            self._checkpoints.abort()

    def store(self) -> Checkpoints:
        from karox6.core.checkpoint import Checkpoints

        if self._checkpoints is None:
            self._checkpoints = Checkpoints(self.chat.config.home, Path(self.chat.config.workspace))
        return self._checkpoints

    async def snapshot(self, last: asyncio.Future[str | None] | None = None) -> str | None:
        """The workspace recorded now, once ``last`` is done; None when snapshots are off or
        unavailable."""
        if not self.chat.snapshots:
            return None
        if last is not None:
            await asyncio.wait({last})
        return await asyncio.to_thread(self.store().snapshot)

    async def begin(self, prompt: str) -> TurnRecord:
        """Begin the snapshot before the turn. A slow one (a huge project, a busy computer)
        goes on beside the first request to the model; the first change waits for it."""
        chat = self.chat
        messages = chat.session.messages
        record = TurnRecord(
            prompt=prompt,
            anchor=messages[-1] if messages else None,
            before=None,
            after=None,
            session_id=chat.session.session_id,
        )
        if chat.snapshots and not self.store().disabled:
            last = self._turns[-1].after if self._turns else None
            record.before = asyncio.ensure_future(self.snapshot(last))
            if self.first_snapshot is None:
                self.first_snapshot = record.before
            await asyncio.wait({record.before}, timeout=SNAPSHOT_WAIT_S)
            chat.session.before_change = lambda: self._before_known(record)
        return record

    async def _before_known(self, record: TurnRecord) -> None:
        """The turn is about to change files: from here on its first snapshot would be wrong."""
        before = record.before
        if before is None:
            return
        await asyncio.wait({before}, timeout=SNAPSHOT_CHANGE_WAIT_S)
        if before.done() and before.result() is not None:
            return
        record.before = None
        if self.first_snapshot is before:
            self.first_snapshot = None
        why = self.store().disabled or "recording the project takes too long"
        text = f"/undo will not bring back the files of this turn ({why})"
        self.chat.write(self.chat.paint("yellow", f"  {text}") + "\n")

    def finish(self, record: TurnRecord) -> None:
        """The turn is over (finished, failed or stopped): it can be undone. The snapshot
        of its result starts now, in a thread."""
        self._turns.append(record)
        del self._turns[:-UNDO_DEPTH]
        self._undone.clear()  # a new turn: nothing left to redo
        self.chat.session.before_change = None
        if record.before is not None:
            record.after = asyncio.ensure_future(self.snapshot(record.before))

    async def finish_and_wait(self, record: TurnRecord) -> None:
        """Close the turn's record and wait for the snapshot of its result, so that what
        the user changes next is never taken for the turn's work; only a recording slower
        than SNAPSHOT_AFTER_WAIT_S (a huge project) is left to finish in the background."""
        self.finish(record)
        if record.after is not None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(record.after), SNAPSHOT_AFTER_WAIT_S)

    def forget(self) -> None:
        self._turns.clear()
        self._undone.clear()
        self.first_snapshot = None

    def _rewind_to(self, record: TurnRecord) -> list[Message] | None:
        """Drop the turn's messages; None when its start is no longer in the history
        (compaction replaced it)."""
        chat = self.chat
        messages = chat.session.messages
        if record.anchor is None:
            return chat.session.rewind(0)
        for index in range(len(messages) - 1, -1, -1):
            if messages[index] is record.anchor:
                return chat.session.rewind(index + 1)
        return None

    async def _move_files(self, record: TurnRecord, *, back: bool) -> str:
        """Move the turn's files back (undo) or forward (redo); a line for the user."""
        before = await record.before if record.before is not None else None
        after = await record.after if record.after is not None else None
        if before is None or after is None:
            why = self.store().disabled if self.chat.snapshots else "snapshots are off (--no-undo)"
            return f"files were not recorded ({why or 'no snapshot'}): only the messages moved"
        source, target = (after, before) if back else (before, after)
        current = await self.snapshot()
        if current is None:
            return f"files left as they are ({self.store().disabled})"
        from karox6.core.checkpoint import CheckpointError

        try:
            changed, skipped = await asyncio.to_thread(self.store().move, source, target, current)
        except (CheckpointError, OSError) as exc:
            return f"files left as they are ({exc})"
        if not changed and not skipped:
            return "no files to change"
        parts = []
        if changed:
            shown = ", ".join(plain_text(p) for p in changed[:6])
            more = f" and {len(changed) - 6} more" if len(changed) > 6 else ""
            verb = "restored" if back else "re-applied"
            plural = "s" if len(changed) != 1 else ""
            parts.append(f"{verb} {len(changed)} file{plural}: {shown}{more}")
        if skipped:
            shown = ", ".join(plain_text(p) for p in skipped[:6])
            parts.append(f"left alone (changed since): {shown}")
        return "; ".join(parts)

    async def undo(self) -> None:
        chat = self.chat
        if not self._turns:
            chat.write("nothing to undo (only turns of this chat can be taken back)\n")
            return
        record = self._turns.pop()
        files = await self._move_files(record, back=True)
        later, repair = chat.session.later, record.prompt == REPAIR
        if later is not None and not await later.still_true():
            chat.checks.stop(later)  # what it checks is taken back
        if later is not None and repair:  # the fault is back, and the model forgets its report
            later.found = later.told
        dropped = self._rewind_to(record)
        title = clip(plain_text(record.prompt), 70)
        chat.write(f"undid: {chat.paint('bold', title)}\n")
        chat.write(chat.paint("dim", f"  {files}") + "\n")
        if dropped is None:
            # The turn's start was summarised away: the model must still learn of it.
            chat.session.note_for_model(
                "undo",
                "[The user undid the last turn: the files it changed are back to their state "
                "before it. Do not assume those changes exist.]",
            )
            chat.write(chat.paint("dim", "  the conversation was compacted since: kept") + "\n")
        self._undone.append((record, dropped or []))
        if chat._prefill is not None and dropped is not None and not repair:
            chat._prefill(record.prompt)
            hint = "  your message is back in the input line; /redo puts the turn back"
        else:
            hint = "  /redo puts the turn back"
        chat.write(chat.paint("dim", hint) + "\n")
        chat.ahead.start()

    async def redo(self) -> None:
        chat = self.chat
        if not self._undone:
            chat.write("nothing to redo\n")
            return
        record, dropped = self._undone.pop()
        files = await self._move_files(record, back=False)
        if dropped:
            chat.session.extend(dropped)
        else:  # the undo left a note instead (undo): it no longer holds
            chat.session.note_for_model(
                "redo", "[The user put that turn back: the files hold its changes again.]"
            )
        self._turns.append(record)
        title = clip(plain_text(record.prompt), 70)
        chat.write(f"redid: {chat.paint('bold', title)}\n")
        chat.write(chat.paint("dim", f"  {files}") + "\n")
        chat.ahead.start()
