"""What the chat tells about itself: ``/status``, ``/cost``, ``/copy``, ``/export``."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from karox6.chat_features import last_code_block
from karox6.tui_text import plain_text, thousands

if TYPE_CHECKING:
    from karox6.core.session import Session
    from karox6.tui import ChatApp


def _unpriced(session: Session) -> str:
    count = session.review.unpriced
    return f" and {count} review(s) of unknown price" if count else ""


class Reports:
    def __init__(self, chat: ChatApp) -> None:
        self.chat = chat

    async def copy(self, arg: str) -> None:
        """``/copy``, ``/copy code``, ``/copy N``: an answer or its last code block
        onto the system clipboard (drag-selecting text copies any piece of it)."""
        chat = self.chat
        from karox6.clipboard import ClipboardError, in_daemon_thread

        session = getattr(chat, "session", None)
        answers = [
            m.content.rstrip()
            for m in (session.messages if session is not None else [])
            if m.role == "assistant" and m.content.strip()
        ]
        low = arg.lower()
        if low == "code":
            if not answers:
                chat.write("nothing to copy yet\n")
                return
            text = last_code_block(answers[-1])
            if text is None:
                chat.write("the last answer has no code block\n")
                return
            what = "code block"
        else:
            if low and not (low.isascii() and low.isdigit() and len(low) <= 9):
                chat.write("usage: /copy, /copy code or /copy N\n")
                return
            n = int(low) if low else 1
            if n < 1 or n > len(answers):
                if answers:
                    chat.write(f"there is no answer {n} (only {len(answers)} so far)\n")
                else:
                    chat.write("nothing to copy yet\n")
                return
            text = answers[-n]
            what = f"answer {n}" if n > 1 else "answer"
        try:
            how = await in_daemon_thread(chat._copy_text, text)
        except ClipboardError as exc:
            chat.write(chat.paint("yellow", f"  {exc}") + "\n")
            return
        via = " via OSC 52" if how == "osc52" else ""
        chat.write(chat.paint("dim", f"  copied {len(text)} chars ({what}){via}") + "\n")

    def export(self, arg: str) -> None:
        chat = self.chat
        from karox6.chat_features import conversation_markdown

        session = chat.session
        if not any(m.role == "user" for m in session.messages):
            chat.write("nothing to export yet\n")
            return
        target = Path(arg).expanduser() if arg else Path(f"karox-{session.session_id}.md")
        if not target.is_absolute():
            target = Path(chat.config.workspace) / target
        title = f"KaroX session {session.session_id} ({chat.config.model})"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(conversation_markdown(session.messages, title), encoding="utf-8")
        except OSError as exc:
            chat.write(chat.paint("red", f"cannot write {target}: {exc}") + "\n")
            return
        chat.write(f"exported to {plain_text(str(target))}\n")

    def _context(self, *, with_threshold: bool = False) -> str:
        chat = self.chat
        used = chat.session.context_tokens() if chat.session.messages else 0
        window = chat.config.effective_window(chat.session.window_hint())
        pct = min(round(used / window * 100), 100) if window else 0
        base = f"{thousands(used)} / {thousands(window)} ({pct}%)"
        if with_threshold:
            return f"{base}, compacts at {thousands(chat.session.context.threshold())}"
        return base

    def status(self) -> None:
        chat = self.chat
        s = chat.session
        usage = s.usage.to_dict()
        lines = [
            f"session    {s.session_id}",
            f"model      {chat.config.model} ({chat.config.provider_name})",
            f"knows      {s.model().describe()}",
            f"workspace  {s.workspace}",
            f"messages   {len(s.messages)}",
            f"context    {self._context()}",
            f"tokens     {usage.get('input_tokens', 0)} in "
            f"({usage.get('cached_tokens', 0)} cached) / "
            f"{usage.get('output_tokens', 0)} out",
            f"dangerous  {chat.approval_mode}",
        ]
        if chat.config.price:
            lines.append(f"cost       ${s.cost_usd:.4f}{_unpriced(s)}")
        bridge = chat.bridge.instance
        if bridge is not None and bridge.running():
            # not the whole address: it ends with the key to this computer
            host = urlsplit(bridge.url or "").hostname or "starting"
            lines.append(f"bridge     {bridge.mode} {host} (/bridge url shows the address)")
        chat.write("\n".join(lines) + "\n")

    def cost(self) -> None:
        chat = self.chat
        s = chat.session
        u = s.usage
        total = u.input_tokens + u.output_tokens
        lines = [
            f"model      {chat.config.model} ({chat.config.provider_name})",
            f"requests   {u.requests}",
            f"input      {u.input_tokens:,} ({u.cached_tokens:,} cached)",
            f"output     {u.output_tokens:,} ({u.reasoning_tokens:,} reasoning)",
            f"total      {total:,} tokens",
            f"context    {self._context(with_threshold=True)}",
        ]
        if chat.config.price:
            lines.append(f"cost       ${s.cost_usd:.4f}{_unpriced(s)}")
        else:
            lines.append(
                "cost       "
                + chat.paint("dim", "not configured (set --price-input / --price-output)")
            )
        chat.write("\n".join(lines) + "\n")
