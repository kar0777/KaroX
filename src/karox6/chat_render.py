"""How a turn looks in the terminal: answers, tool calls, errors, the footer."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from karox6.chat_features import diff_preview
from karox6.core import events as ev
from karox6.core.digest import brief, clip, explain_error, is_tool_failure, outcome
from karox6.tui_markdown import Markdown
from karox6.tui_text import clip_cells, open_fence, plain_text, thousands

if TYPE_CHECKING:
    from karox6.core.messages import Message, ToolCall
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


def _replayed_tool(m: Message, made: ToolCall | None) -> ev.ToolFinished:
    name = made.name if made is not None else (m.name or "tool")
    # The exit code is not stored with the message: its marker line tells it,
    # so a failed command shows as failed again.
    codes = _EXIT_CODE.findall(m.content)
    meta = {"exit_code": int(codes[-1])} if codes else {}
    return ev.ToolFinished(m.tool_call_id or "", name, m.is_error, m.content, -1, meta=meta)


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
        chat = self.chat
        p, g = chat.paint, chat.glyph
        if isinstance(event, ev.TextDelta | ev.ReasoningDelta | ev.AssistantMessage):
            self._show_reply(event)
            return
        if isinstance(event, ev.UsageUpdate | ev.RunStarted):
            self._last_retry = ""  # a reply came (or a new turn): a new refusal is news
            self._flagged = event.flagged if isinstance(event, ev.UsageUpdate) else ""
            return
        if isinstance(event, ev.ApprovalRequested | ev.ApprovalResolved):
            return
        self.end_stream()
        if isinstance(event, ev.ToolStarted):
            chat.work.active_tools[event.call_id] = event
        elif isinstance(event, ev.ToolFinished):
            self._tool_finished(event)
        elif isinstance(event, ev.Retry):
            self.streamed_text = False
            chat.work.phase = f"Retrying model (attempt {event.attempt})"
            error = clip(plain_text(explain_error(event.error)[0]), 140)
            # The same refusal again (a busy provider answers 429 a dozen times): one line
            # says it, the activity line counts the attempts.
            if error != self._last_retry:
                self._last_retry = error
                chat.write(
                    p("warning", f"  {g['warn']} retry {event.attempt}")
                    + p("muted", f" in {event.delay_s:.0f}s: {error}")
                    + "\n"
                )
        elif isinstance(event, ev.Notice):
            chat.write(p("warning", f"  [{event.kind}] {plain_text(event.text)}") + "\n")
        elif isinstance(event, ev.Compacted):
            chat.write(
                p(
                    "muted",
                    f"  context compacted ({event.mode}): "
                    f"{event.tokens_before} -> {event.tokens_after} tokens",
                )
                + "\n"
            )
        elif isinstance(event, ev.ErrorEvent):
            line, hint = explain_error(event.message)
            chat.write(p("error", f"{g['fail']} error: {plain_text(line)}") + "\n")
            if hint:
                chat.write(p("accent", f"  {g['arrow']} ") + p("muted", hint) + "\n")
            self._error_shown = True
        elif isinstance(event, ev.RunFinished):
            self._run_finished(event)

    def _show_reply(self, event: ev.TextDelta | ev.ReasoningDelta | ev.AssistantMessage) -> None:
        chat = self.chat
        paint = chat.paint
        if isinstance(event, ev.TextDelta):
            self._open("text")
            chat.work.phase = "Model responding"
            self.streamed_text = True
            text = plain_text(event.text)
            done = self._md.feed(text)
            if done:
                chat.write(done)
                self._stream_newline = done.endswith("\n")
            if self.live is not None:
                self.live(self._md.partial())
        elif isinstance(event, ev.ReasoningDelta):
            chat.work.phase = "Model thinking"
            if chat.show_reasoning:
                self._open("reasoning")
                text = plain_text(event.text)
                chat.write(paint("muted+italic", text))
                if text:
                    self._stream_newline = text.endswith("\n")
        else:
            if event.text and not self.streamed_text:
                self._open("text")
                text = self._md.feed(plain_text(event.text).rstrip() + "\n") + self._md.flush()
                chat.write(text)
                self._stream_newline = text.endswith("\n")
            self.streamed_text = False
            self.end_stream()

    def _run_finished(self, event: ev.RunFinished) -> None:
        chat = self.chat
        chat.work.phase = "Finishing"
        chat._last_turn_s = event.elapsed_s
        chat.write(self._footer(event) + "\n")
        if event.status == "completed" and (self._flagged or open_fence(event.final_text)):
            chat.write(
                chat.paint(
                    "muted",
                    "  the answer may have been cut off by the provider; "
                    'say "continue" to get the rest',
                )
                + "\n"
            )
        self._error_shown = False

    def _tool_finished(self, event: ev.ToolFinished) -> None:
        chat = self.chat
        if self._text_before_tools:
            chat.write("\n")  # the model's words, then a gap, then what it ran
            self._text_before_tools = False
        start = chat.work.active_tools.pop(event.call_id, None)
        chat.work.phase = "Model thinking"
        self.had_tools = True
        block = _ToolBlock(self, event, start)
        output = self._tool_output_lines(event)
        if output and len(block.full) == 1:
            block.add_output(output)
        if self.write_block is not None and block.full != block.short:
            self.write_block("".join(block.short), "".join(block.full))
        else:
            chat.write("".join(block.short))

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
            clip_cells(plain_text(line.expandtabs(4)).rstrip(), 400)
            for line in event.output.strip("\n").splitlines()
        ]
        lines = [line for line in lines if line.strip() and not _EXIT_LINE.match(line)]
        return lines if len(lines) > 1 else []  # one line: the summary shows it

    def diff_stats(self, added: int, removed: int) -> str:
        return f"{self.chat.paint('green', f'+{added}')} {self.chat.paint('red', f'-{removed}')}"

    def _footer(self, event: ev.RunFinished) -> str:
        # this turn's numbers: the session's totals made a later turn look like it had
        # changed files it never touched (and spent every earlier turn's tokens)
        chat = self.chat
        usage = event.run_usage or event.usage
        files = event.files_changed if event.run_files is None else event.run_files
        g = chat.glyph
        sent, received = (thousands(usage.get(k, 0)) for k in ("input_tokens", "output_tokens"))
        parts = [f"{event.steps} steps", f"{event.elapsed_s:.0f}s", f"{sent} in / {received} out"]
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
        head = chat.paint(
            "success" if done else "warning", f"{g['ok'] if done else g['warn']} {event.status}"
        )
        reason = ""
        if event.reason and not done and not self._error_shown:
            # (an error was just printed in full above the footer: not twice)
            reason = f" {clip(plain_text(explain_error(event.reason)[0]), 160)}"
        return f"{head}{reason}" + chat.paint("muted", g["dot"] + g["dot"].join(parts).strip())

    def _open(self, kind: str) -> None:
        chat = self.chat
        if self.stream != kind:
            self.end_stream()
            if kind == "text" and self.had_tools:
                chat.write("\n")
                self.had_tools = False
            self.stream = kind
            if kind == "reasoning":
                chat.write(chat.paint("muted+italic", "thinking: "))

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
        chat = self.chat
        p, g = chat.paint, chat.glyph
        messages = [m for m in chat.session.messages if m.role != "system"]
        asked = [i for i, m in enumerate(messages) if m.role == "user" and not m.meta.get("kind")]
        if not asked:
            return
        start = asked[-turns] if len(asked) > turns else 0
        if start:
            chat.write(p("muted", f"… {start} earlier messages not shown") + "\n")

        def show_user(m: Message) -> None:
            if m.meta.get("kind") in (None, "compaction"):
                lines = plain_text(m.content).split("\n")
                if m.meta.get("kind"):
                    lines = ["(summary of the earlier conversation)"]
                self.end_stream()
                head = p("accent+bold", g["prompt"]) + p("user", lines[0])
                rest = [p("muted", g["more"]) + p("user", line) for line in lines[1:]]
                chat.write("\n".join([head, *rest]) + "\n")

        calls: dict[str, ToolCall] = {}
        for m in messages[start:]:
            if m.role == "user":
                show_user(m)
            elif m.role == "assistant":
                if m.content.strip():
                    self.show(ev.AssistantMessage(step=0, text=m.content))
                for call in m.tool_calls:
                    calls[call.id] = call
                    self.show(ev.ToolStarted(call.id, call.name, call.arguments))
            elif m.role == "tool":
                self.show(_replayed_tool(m, calls.pop(m.tool_call_id or "", None)))
        self.end_stream()
        chat.work.active_tools.clear()  # calls the history has no result for
        self.had_tools = False


class _ToolBlock:
    """The collapsed and expanded versions of one tool result."""

    def __init__(
        self, view: Renderer, event: ev.ToolFinished, start: ev.ToolStarted | None
    ) -> None:
        self.view = view
        self.paint, self.glyph = view.chat.paint, view.chat.glyph
        p, g = self.paint, self.glyph
        name = " ".join(plain_text(event.name).split())[:80]
        target = plain_text(brief(start.arguments)) if start is not None else ""
        self.pad = "    " if "/" in name else ""  # a subagent's call
        failed = is_tool_failure(event)
        preview = None if failed else start

        bullet = p("error" if failed else "success", g["tool"])
        # The tool line steps back (muted name and target): the model's own words stay
        # the brightest text on screen; the bullet keeps the success / failure colour.
        head = f"{self.pad}{bullet} {p('muted+bold', name)}" + (
            f" {p('muted', target)}" if target else ""
        )
        mark = p("error", g["fail"]) if failed else p("success", g["ok"])
        stats = _edit_diff_stats(event.name, preview.arguments) if preview is not None else None
        if stats is None:
            summary = plain_text(outcome(event)).replace(" · ", g["dot"])
            detail = p("error" if failed else "muted", summary)
        else:
            detail = view.diff_stats(*stats)
        # A replayed call (duration -1) took no time now: no duration shown.
        took = (
            p("muted", f"{g['dot']}{event.duration_ms / 1000:.1f}s")
            if event.duration_ms >= 0
            else ""
        )
        line = f"{head}  {mark}" + (f" {detail}" if detail else "") + f"{took}\n"
        self.short, self.full = [line], [line]
        if preview is not None:
            self._add_diff(event, preview)

    def _add_diff(self, event: ev.ToolFinished, start: ev.ToolStarted) -> None:
        p = self.paint
        # What the edit changed, right under its line (the whole change: /diff).
        colors = {"-": "error+del_bg", "+": "success+add_bg", "…": "muted"}
        # Tinted lines run to the edge, as a diff viewer draws them: "erase to the end
        # of the line" paints the rest in the current background.
        tinted = bool(p.enabled and p.theme.sgr("add_bg"))

        def row(kind: str, text: str) -> str:
            fill = "\x1b[K" if tinted and kind != "…" else ""
            return f"{self.pad}  {p(colors[kind], text + fill)}\n"

        args = event.name, start.arguments, event.meta
        self.short += [row(*r) for r in diff_preview(*args)]
        self.full += [row(*r) for r in diff_preview(*args, 400)]

    def add_output(self, output: list[str]) -> None:
        p, g = self.paint, self.glyph
        shown = output[-200:]
        lead = f"{self.pad}  {p('subtle', g['result'])}"
        rest = f"{self.pad}    "
        if len(output) > len(shown):
            self.full.append(
                lead + p("muted", f"… {len(output) - len(shown)} earlier lines") + "\n"
            )
            lead = rest
        for n, text in enumerate(shown):
            self.full.append((lead if n == 0 else rest) + p("muted", text) + "\n")
        if self.view.write_block is not None:
            count = f"{len(output)} line{'s' if len(output) != 1 else ''}"
            self.short.append(f"{self.pad}  " + p("subtle", f"… {count} (ctrl+o to expand)") + "\n")
