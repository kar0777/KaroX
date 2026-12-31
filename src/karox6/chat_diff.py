"""``/diff``: what changed in the workspace this session."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

from karox6.tui_text import _plain_text

if TYPE_CHECKING:
    from karox6.tui import ChatApp

DIFF_CAP = 40_000


async def show_diff(chat: ChatApp) -> None:
    from karox6.mcp.run_record import git_diff

    workspace = chat.session.workspace
    text, untracked = await asyncio.to_thread(git_diff, workspace, chat.session.files.git_base)
    if text is None and chat.history.first_snapshot is not None:
        # no git repository: the session's own snapshots (the ones /undo uses) know
        # what the workspace looked like before this session's first turn
        first, now = await chat.history.first_snapshot, await chat.history.snapshot()
        if first is not None and now is not None:
            with contextlib.suppress(Exception):
                text = await asyncio.to_thread(chat.history.store().diff, first, now)
                untracked = []
    if text is None:
        changed = await asyncio.to_thread(chat.session.files.changed_files)
        chat.write("not a git repository; files changed this session:\n")
        for path in changed or ["(none)"]:
            chat.write(f"  {_plain_text(path)}\n")
        return
    if not text.strip() and not untracked:
        chat.write("no changes\n")
        return
    if text.strip():
        files, added, removed = diff_summary(text)
        label = f"{files} file{'s' if files != 1 else ''} changed"
        chat.write(f"{chat.paint('dim', label)}  {chat.view.diff_stats(added, removed)}\n")
    shown = text[:DIFF_CAP]
    in_hunk = False
    for line in shown.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
        elif line.startswith("@@ "):
            in_hunk = True
        chat.write(_colored(chat, _plain_text(line), in_hunk=in_hunk) + "\n")
    if len(text) > DIFF_CAP:
        chat.write(chat.paint("dim", f"... {len(text) - DIFF_CAP} more characters") + "\n")
    if untracked:
        chat.write(chat.paint("bold", "untracked:") + "\n")
        for path in untracked[:50]:
            chat.write(chat.paint("green", f"  {_plain_text(path)}") + "\n")


def _colored(chat: ChatApp, line: str, *, in_hunk: bool) -> str:
    if not in_hunk and line.startswith(("+++ ", "--- ", "diff --git ", "index ")):
        return chat.paint("bold", line)
    if line.startswith("+"):
        return chat.paint("success+add_bg", line)
    if line.startswith("-"):
        return chat.paint("error+del_bg", line)
    if line.startswith("@@"):
        return chat.paint("cyan", line)
    return line


def diff_summary(diff_text: str) -> tuple[int, int, int]:
    """Return (files_changed, added_lines, removed_lines) from a unified git diff."""
    files = 0
    added = 0
    removed = 0
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            files += 1
            in_hunk = False
        elif line.startswith("@@ "):
            in_hunk = True
        elif in_hunk and line.startswith("+"):
            added += 1
        elif in_hunk and line.startswith("-"):
            removed += 1
    return files, added, removed
