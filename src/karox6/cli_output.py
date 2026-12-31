"""What ``karox run`` prints, and how it asks before a dangerous command."""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from karox6.core.events import Event
    from karox6.tools.base import ApprovalRequest


def _approver(mode: str | None, *, json_mode: bool) -> Any:
    from karox6.tools.base import deny_all

    if mode is None:
        mode = "ask" if (sys.stdin.isatty() and not json_mode) else "deny"
    if mode == "deny":
        return deny_all
    if mode == "allow":

        async def allow(_request: ApprovalRequest) -> bool:
            return True

        return allow

    async def ask(request: ApprovalRequest) -> bool:
        import asyncio

        from karox6.tui_text import _plain_text

        asked = f"[karox] {request.reason}\n  rule: {request.rule}\n  command: {request.summary}"
        sys.stderr.write(f"\n{_plain_text(asked)}\n  Run it? [y/N] ")
        sys.stderr.flush()
        answer = await asyncio.to_thread(sys.stdin.readline)
        return answer.strip().lower() in ("y", "yes")

    return ask


class _JsonRenderer:
    def __call__(self, event: Event) -> None:
        sys.stdout.write(json.dumps(event.to_dict(), ensure_ascii=False, default=str) + "\n")
        sys.stdout.flush()


class _TextRenderer:
    """Plain headless output: assistant text on stdout, tool activity on stderr."""

    def __init__(self) -> None:
        self._open_text = False
        self._streamed = False

    def __call__(self, event: Event) -> None:
        data = event.to_dict()
        kind = event.type
        if kind == "text_delta":
            sys.stdout.write(data["text"])
            sys.stdout.flush()
            self._open_text = True
            self._streamed = True
            return
        if kind == "assistant_message":
            # Without SSE (--no-sse) no deltas arrive: the whole reply comes here.
            if not self._streamed and data["text"]:
                sys.stdout.write(data["text"].rstrip("\n") + "\n")
                sys.stdout.flush()
            self._streamed = False
        elif kind == "retry":
            # A failed partial stream is replayed in full by the retry.
            self._streamed = False
        if self._open_text and kind != "reasoning_delta":
            sys.stdout.write("\n")
            # Flushed before the stderr line below: with both streams in one pipe
            # (`2>&1 | ...`) the tool line was glued to the end of the reply.
            sys.stdout.flush()
            self._open_text = False
        if kind == "tool_started":
            from karox6.core.digest import brief

            sys.stderr.write(f"> {data['name']} {brief(data['arguments'], 160)}\n")
        elif kind == "tool_finished":
            from karox6.core.digest import outcome
            from karox6.core.events import ToolFinished

            mark = "x" if data["is_error"] else "ok"
            told = outcome(event, 160) if isinstance(event, ToolFinished) else ""  # as the chat
            sys.stderr.write(f"  [{mark} {data['duration_ms']} ms] {told}\n")
        elif kind in ("notice", "retry", "error", "compacted", "approval_requested"):
            sys.stderr.write(f"[{kind}] {json.dumps(data, ensure_ascii=False)[:300]}\n")
        elif kind == "run_finished":
            cost = data.get("cost_usd")
            cost_text = f", ${cost:.4f}" if isinstance(cost, float) else ""
            usage = data["usage"]
            sys.stderr.write(
                f"\n[{data['status']}] {data['reason'] or 'done'}: {data['steps']} steps, "
                f"{data['elapsed_s']}s, {usage['input_tokens']} in / {usage['output_tokens']} out"
                f"{cost_text}; session {data['session_id']}\n"
            )
        sys.stderr.flush()
