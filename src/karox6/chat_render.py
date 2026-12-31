"""How a turn looks in the terminal: answers, tool calls, errors, the footer."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from karox6.chat_features import (
    diff_preview,
)
from karox6.core import events as ev
from karox6.core.digest import brief, clip, explain_error, is_tool_failure, outcome
from karox6.tui_markdown import Markdown
from karox6.tui_text import (
    _k,
    _plain_text,
    clip_cells,
    open_fence,
)

if TYPE_CHECKING:
    from karox6.core.messages import ToolCall
    from karox6.tui import ChatApp

_EXIT_LINE = re.compile(r"^\[exit code:\s*-?\d+")


_EXIT_CODE = re.compile(r"^\[exit code:\s*(-?\d{1,10})\b", re.MULTILINE)


REPLAY_TURNS = 10  # exchanges a resumed session shows


def _edit_diff_stats(name: str, arguments: str) -> tuple[int, int] | None:
    """Return (added_lines, removed_lines) for edit/apply_patch calls when parseable."""
    base = name.rsplit("/", 1)[-1]
    try:
        data = json.loads(arguments)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if base == "edit":
        old = data.get("old_string")
        new = data.get("new_string")
        if isinstance(old, str) and isinstance(new, str):
            removed = len(old.splitlines()) if old else 0
            added = len(new.splitlines()) if new else 0
            return added, removed
    if base == "apply_patch":
        patch = data.get("patch") or data.get("input")
        if isinstance(patch, str):
            added = sum(
                1 for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++")
            )
            removed = sum(
                1 for ln in patch.splitlines() if ln.startswith("-") and not ln.startswith("---")
            )
            return added, removed
    return None


class Renderer:
    def __init__(
        self,
        chat: ChatApp,
        live: Callable[[str], None] | None,
        write_block: Callable[[str, str], None] | None,
    ) -> None:
        self.chat = chat
        self.write_block = write_block  # (collapsed, expanded): Ctrl+O switches them
        self.live = live  # shows the line of the answer still being streamed
        self._md = Markdown(self.chat.paint, self.chat.glyph, self.chat._columns)
        self.stream: str | None = None  # "text" | "reasoning" while a delta stream is open
        self.streamed_text = False
        self._stream_newline = False
        self._text_before_tools = False  # the model wrote text: a gap before tool lines
        self._last_retry = ""  # the last retry reason written (repeats stay on the activity line)
        self._flagged = ""  # the server flagged the turn's last reply as broken
        self.had_tools = False
        self._error_shown = False  # this turn's error line is on screen

    def show(self, event: ev.Event) -> None:
        p, g = self.chat.paint, self.chat.glyph
        if isinstance(event, ev.TextDelta):
            self._open("text")
            self.chat._phase = "Model responding"
            self.streamed_text = True
            text = _plain_text(event.text)
            done = self._md.feed(text)
            if done:
                self.chat.write(done)
                self._stream_newline = done.endswith("\n")
            if self.live is not None:
                self.live(self._md.partial())
            return
        if isinstance(event, ev.ReasoningDelta):
            self.chat._phase = "Model thinking"
            if self.chat.show_reasoning:
                self._open("reasoning")
                text = _plain_text(event.text)
                self.chat.write(p("muted+italic", text))
                if text:
                    self._stream_newline = text.endswith("\n")
            return
        if isinstance(event, ev.AssistantMessage):
            if event.text and not self.streamed_text:
                self._open("text")
                text = self._md.feed(_plain_text(event.text).rstrip() + "\n") + self._md.flush()
                self.chat.write(text)
                self._stream_newline = text.endswith("\n")
            self.streamed_text = False
            self.end_stream()
            return
        if isinstance(event, ev.UsageUpdate | ev.RunStarted):
            self._last_retry = ""  # a reply came (or a new turn): a new refusal is news
            self._flagged = event.flagged if isinstance(event, ev.UsageUpdate) else ""
        if isinstance(
            event, ev.UsageUpdate | ev.RunStarted | ev.ApprovalRequested | ev.ApprovalResolved
        ):
            return
        self.end_stream()
        if isinstance(event, ev.ToolStarted):
            self.chat._active_tools[event.call_id] = event
        elif isinstance(event, ev.ToolFinished):
            self._tool_finished(event)
        elif isinstance(event, ev.Retry):
            self.streamed_text = False
            self.chat._phase = f"Retrying model (attempt {event.attempt})"
            error = clip(_plain_text(explain_error(event.error)[0]), 140)
            # The same refusal again (a busy provider answers 429 a dozen times): one line
            # says it, the activity line counts the attempts.
            if error != self._last_retry:
                self._last_retry = error
                self.chat.write(
                    p("warning", f"  {g['warn']} retry {event.attempt}")
                    + p("muted", f" in {event.delay_s:.0f}s: {error}")
                    + "\n"
                )
        elif isinstance(event, ev.Notice):
            self.chat.write(p("warning", f"  [{event.kind}] {_plain_text(event.text)}") + "\n")
        elif isinstance(event, ev.Compacted):
            self.chat.write(
                p(
                    "muted",
                    f"  context compacted ({event.mode}): "
                    f"{event.tokens_before} -> {event.tokens_after} tokens",
                )
                + "\n"
            )
        elif isinstance(event, ev.ErrorEvent):
            line, hint = explain_error(event.message)
            self.chat.write(p("error", f"{g['fail']} error: {_plain_text(line)}") + "\n")
            if hint:
                self.chat.write(p("accent", f"  {g['arrow']} ") + p("muted", hint) + "\n")
            self._error_shown = True
        elif isinstance(event, ev.RunFinished):
            self.chat._phase = "Finishing"
            self.chat._last_turn_s = event.elapsed_s
            self.chat.write(self._footer(event) + "\n")
            if event.status == "completed" and (self._flagged or open_fence(event.final_text)):
                self.chat.write(
                    self.chat.paint(
                        "muted",
                        "  the answer may have been cut off by the provider; "
                        'say "continue" to get the rest',
                    )
                    + "\n"
                )
            self._error_shown = False

    def _tool_finished(self, event: ev.ToolFinished) -> None:
        if self._text_before_tools:
            self.chat.write("\n")  # the model's words, then a gap, then what it ran
            self._text_before_tools = False
        start = self.chat._active_tools.pop(event.call_id, None)
        self.chat._phase = "Model thinking"
        self.had_tools = True
        p, g = self.chat.paint, self.chat.glyph
        name = " ".join(_plain_text(event.name).split())[:80]
        target = _plain_text(brief(start.arguments)) if start is not None else ""
        pad = "    " if "/" in name else ""  # a subagent's call
        failed = is_tool_failure(event)
        bullet = p("error" if failed else "success", g["tool"])
        # The tool line steps back (muted name and target): the model's own words stay
        # the brightest text on screen; the bullet keeps the success / failure colour.
        head = f"{pad}{bullet} {p('muted+bold', name)}" + (
            f" {p('muted', target)}" if target else ""
        )
        mark = p("error", g["fail"]) if failed else p("success", g["ok"])
        stats = (
            _edit_diff_stats(event.name, start.arguments)
            if start is not None and not failed
            else None
        )
        if stats is None:
            summary = _plain_text(outcome(event)).replace(" · ", g["dot"])
            detail = p("error" if failed else "muted", summary)
        else:
            detail = self.diff_stats(*stats)
        # A replayed call (duration -1) took no time now: no duration shown.
        took = (
            p("muted", f"{g['dot']}{event.duration_ms / 1000:.1f}s")
            if event.duration_ms >= 0
            else ""
        )
        line = f"{head}  {mark}" + (f" {detail}" if detail else "") + f"{took}\n"
        short = [line]
        full = [line]
        if start is not None and not failed:
            # What the edit changed, right under its line (the whole change: /diff).
            colors = {"-": "error+del_bg", "+": "success+add_bg", "…": "muted"}
            # Tinted lines run to the edge, as a diff viewer draws them: "erase to the end
            # of the line" paints the rest in the current background.
            tinted = bool(p.enabled and p.theme.sgr("add_bg"))

            def row(kind: str, text: str) -> str:
                fill = "\x1b[K" if tinted and kind != "…" else ""
                return f"{pad}  {p(colors[kind], text + fill)}\n"

            short += [row(*r) for r in diff_preview(event.name, start.arguments, event.meta)]
            full += [row(*r) for r in diff_preview(event.name, start.arguments, event.meta, 400)]
        output = self._tool_output_lines(event)
        if output and len(full) == 1:
            shown = output[-200:]
            lead = f"{pad}  {p('subtle', g['result'])}"
            rest = f"{pad}    "
            if len(output) > len(shown):
                full.append(lead + p("muted", f"… {len(output) - len(shown)} earlier lines") + "\n")
                lead = rest
            for n, text in enumerate(shown):
                full.append((lead if n == 0 else rest) + p("muted", text) + "\n")
            if self.write_block is not None:
                count = f"{len(output)} line{'s' if len(output) != 1 else ''}"
                short.append(f"{pad}  " + p("subtle", f"… {count} (ctrl+o to expand)") + "\n")
        if self.write_block is not None and full != short:
            self.write_block("".join(short), "".join(full))
        else:
            self.chat.write("".join(short))

    def _tool_output_lines(self, event: ev.ToolFinished) -> list[str]:
        """The output worth expanding under a tool's line: a command's output, or the
        rest of an error. Reads, searches and listings stay one line."""
        base = event.name.rsplit("/", 1)[-1]
        shell = base in ("bash", "shell", "powershell", "pwsh", "job_output")
        if not shell and not is_tool_failure(event):
            return []
        # clip_cells, not digest.clip: that one squeezes whitespace for one-line
        # summaries and flattened the indentation of code and diffs here.
        lines = [
            clip_cells(_plain_text(line.expandtabs(4)).rstrip(), 400)
            for line in event.output.strip("\n").splitlines()
        ]
        lines = [line for line in lines if line.strip() and not _EXIT_LINE.match(line)]
        return lines if len(lines) > 1 else []  # one line: the summary shows it

    def diff_stats(self, added: int, removed: int) -> str:
        return f"{self.chat.paint('green', f'+{added}')} {self.chat.paint('red', f'-{removed}')}"

    def _footer(self, event: ev.RunFinished) -> str:
        # this turn's numbers: the session's totals made a later turn look like it had
        # changed files it never touched (and spent every earlier turn's tokens)
        usage = event.run_usage or event.usage
        files = event.files_changed if event.run_files is None else event.run_files
        g = self.chat.glyph
        parts = [
            f"{event.steps} steps",
            f"{event.elapsed_s:.0f}s",
            f"{_k(usage.get('input_tokens', 0))} in / {_k(usage.get('output_tokens', 0))} out",
        ]
        cost = event.run_cost_usd if event.run_usage else event.cost_usd
        if cost is not None:
            parts.append(f"${cost:.4f}")
        if files:
            count = len(files)
            outside = sum(1 for f in files if Path(f).is_absolute())
            text = f"{count} file{'s' if count != 1 else ''} changed"
            if outside:
                text += f", {outside} outside the workspace"
            parts.append(f"{text} (/diff)")
        done = event.status == "completed"
        head = self.chat.paint(
            "success" if done else "warning", f"{g['ok'] if done else g['warn']} {event.status}"
        )
        reason = ""
        if event.reason and not done and not self._error_shown:
            # (an error was just printed in full above the footer: not twice)
            reason = f" {clip(_plain_text(explain_error(event.reason)[0]), 160)}"
        return f"{head}{reason}" + self.chat.paint("muted", g["dot"] + g["dot"].join(parts).strip())

    def _open(self, kind: str) -> None:
        if self.stream != kind:
            self.end_stream()
            if kind == "text" and self.had_tools:
                self.chat.write("\n")
                self.had_tools = False
            self.stream = kind
            if kind == "reasoning":
                self.chat.write(self.chat.paint("muted+italic", "thinking: "))

    def end_stream(self) -> None:
        if self.stream is not None:
            if self.stream == "text":
                self._text_before_tools = True
                rest = self._md.flush()
                if self.live is not None:
                    self.live("")
                if rest:
                    self.chat.write(rest)
                    self._stream_newline = rest.endswith("\n")
            if not self._stream_newline:
                self.chat.write("\n")
            self.stream = None
            self._stream_newline = False

    def replay(self, turns: int = REPLAY_TURNS) -> None:
        """A resumed session: its last ``turns`` exchanges as they looked when they ran
        (messages, answers, one line per tool call), so the user sees where it stopped."""
        p, g = self.chat.paint, self.chat.glyph
        messages = [m for m in self.chat.session.messages if m.role != "system"]
        asked = [i for i, m in enumerate(messages) if m.role == "user" and not m.meta.get("kind")]
        if not asked:
            return
        start = asked[-turns] if len(asked) > turns else 0
        if start:
            self.chat.write(p("muted", f"… {start} earlier messages not shown") + "\n")
        calls: dict[str, ToolCall] = {}
        for m in messages[start:]:
            if m.role == "user":
                if m.meta.get("kind") in (None, "compaction"):
                    lines = _plain_text(m.content).split("\n")
                    if m.meta.get("kind"):
                        lines = ["(summary of the earlier conversation)"]
                    self.end_stream()
                    head = p("accent+bold", g["prompt"]) + p("user", lines[0])
                    rest = [p("muted", g["more"]) + p("user", line) for line in lines[1:]]
                    self.chat.write("\n".join([head, *rest]) + "\n")
            elif m.role == "assistant":
                if m.content.strip():
                    self.show(ev.AssistantMessage(step=0, text=m.content))
                for call in m.tool_calls:
                    calls[call.id] = call
                    self.show(ev.ToolStarted(call.id, call.name, call.arguments))
            elif m.role == "tool":
                made = calls.pop(m.tool_call_id or "", None)
                name = made.name if made is not None else (m.name or "tool")
                # The exit code is not stored with the message: its marker line tells it,
                # so a failed command shows as failed again.
                codes = _EXIT_CODE.findall(m.content)
                meta = {"exit_code": int(codes[-1])} if codes else {}
                finished = ev.ToolFinished(
                    m.tool_call_id or "", name, m.is_error, m.content, -1, meta=meta
                )
                self.show(finished)
        self.end_stream()
        self.chat._active_tools.clear()  # calls the history has no result for
        self.had_tools = False
