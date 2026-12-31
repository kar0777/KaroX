"""What stands where on the screen, and the texts around the conversation."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from prompt_toolkit.filters import Condition, is_searching
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.layout import Dimension, Float, FloatContainer, HSplit, VSplit, Window
from prompt_toolkit.layout.containers import ConditionalContainer
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import PasswordProcessor
from prompt_toolkit.styles import Style

from karox6.tui_scroll import QuietScrollbar
from karox6.tui_status import (
    StatusSnapshot,
    box_bottom,
    box_sides,
    box_top,
    key_hints,
    status_bar_fragments,
)
from karox6.tui_text import Fragments, cell_width, clip_cells, plain_text
from karox6.tui_theme import Theme
from karox6.tui_transcript import TranscriptWindow

if TYPE_CHECKING:
    from karox6.tui_app import FullScreenTui

_MENUS = {
    # theme: (menu, current item, description, current description)
    "dark": ("bg:#1f2335 fg:#c0caf5", "bold bg:#3d59a1 fg:#ffffff", "fg:#7c829c", "fg:#e0e6ff"),
    "light": ("bg:#eef1f5 fg:#24292f", "bold bg:#2563c9 fg:#ffffff", "fg:#6e7781", "fg:#ffffff"),
    "mid": ("bg:#303030 fg:#d0d0d0", "bold bg:#005f87 fg:#ffffff", "fg:#949494", "fg:#e4e4e4"),
    "ansi": (
        "bg:ansibrightblack fg:ansiwhite",
        "bold bg:ansicyan fg:ansiblack",
        "fg:ansigray",
        "fg:ansiblack",
    ),
}


def build_style(color: bool, theme: Theme | None = None) -> Style:
    if not color:
        return Style.from_dict(
            {
                "completion-menu.completion.current": "reverse",
                "question-bar": "bold",
                "secret-bar": "bold",
                "selected": "reverse",
                "pick-current": "reverse",
                "pick-bar": "bold",
                "pick-match": "bold",
            }
        )
    theme = theme or Theme("ansi", 4)
    t = theme.pt
    menu, current, meta, meta_current = _MENUS.get(theme.name, _MENUS["mid"])
    subtle = t("subtle").replace("fg:", "bg:") if "#" in t("subtle") else "bg:ansibrightblack"
    return Style.from_dict(
        {
            "prompt": f"bold {t('accent')}",
            "prompt.more": t("muted"),
            "frame": t("subtle"),
            "question-bar": f"bold {t('warning')}",
            "question-prompt": f"bold {t('warning')}",
            "secret-bar": f"bold {t('accent')}",
            "secret-prompt": f"bold {t('accent')}",
            "completion-menu": menu,
            "completion-menu.completion": menu,
            "completion-menu.completion.current": current,
            "completion-menu.meta.completion": f"{menu} {meta}",
            "completion-menu.meta.completion.current": f"{current} {meta_current}",
            "scrollbar.background": "",
            "scrollbar.button": subtle,
            "selected": "reverse",
            "pick-bar": f"bold {t('accent')}",
            "pick-keys": t("muted"),
            "pick-prompt": f"bold {t('accent')}",
            "pick-item": "",
            "pick-current": current,
            "pick-match": "bold underline",
            "pick-mark": t("accent") if "#" not in current else "",
            "pick-dim": t("muted"),
            "pick-note": t("muted"),
        }
    )


def _line(text: Callable[[], StyleAndTextTuples]) -> Window:
    return Window(
        content=FormattedTextControl(text, show_cursor=False),
        height=1,
        wrap_lines=False,
        always_hide_cursor=True,
    )


def _cells(fragments: Fragments) -> int:
    return sum(cell_width(text) for _, text in fragments)


class ScreenLayout:
    def __init__(self, ui: FullScreenTui) -> None:
        self.ui = ui
        self.transcript_window = TranscriptWindow(
            content=self.ui._transcript,
            wrap_lines=False,
            get_vertical_scroll=lambda _w: self.ui._transcript.scroll.top,
            right_margins=[QuietScrollbar(display_arrows=False)],
            always_hide_cursor=True,
        )

        self.activity_window = _line(self._activity_text)
        self.status_window = _line(self._status_bar_text)
        self.box_top = _line(lambda: self._roles(box_top(self.width(), self.ui._glyph)))
        self.box_bottom = _line(self._box_bottom_text)
        self.input_window = Window(
            content=BufferControl(
                buffer=self.ui._input_buffer,
                search_buffer_control=self.ui._search_toolbar.control,
                preview_search=True,
            ),
            height=Dimension(min=1, max=6),
            dont_extend_height=True,
            wrap_lines=True,
            get_line_prefix=self._input_line_prefix,
        )
        self.answer_window = Window(
            content=BufferControl(buffer=self.ui._answer_buffer),
            height=1,
            wrap_lines=False,
            get_line_prefix=lambda _ln, _wc: [
                ("class:question-prompt", self.ui.dialogs.question_prompt)
            ],
        )
        self.secret_window = Window(
            content=BufferControl(
                buffer=self.ui._secret_buffer, input_processors=[PasswordProcessor()]
            ),
            height=1,
            wrap_lines=False,
            get_line_prefix=lambda _ln, _wc: [
                ("class:secret-prompt", self.ui.dialogs.secret_prompt)
            ],
        )
        self.question_banner = _line(self._question_banner_text)
        self.pick_window = Window(
            content=BufferControl(buffer=self.ui._pick_buffer),
            height=1,
            wrap_lines=False,
            get_line_prefix=lambda _ln, _wc: [("class:pick-prompt", "filter › ")],
        )
        self.pick_list = Window(
            content=FormattedTextControl(self.ui.dialogs.pick_lines, show_cursor=False),
            height=lambda: Dimension.exact(
                self.ui.dialogs.picking.rows() if self.ui.dialogs.picking else 1
            ),
            wrap_lines=False,
            always_hide_cursor=True,
        )
        self.secret_banner = _line(self._secret_banner_text)
        self.attach_window = _line(self._attach_text)

    def build(self) -> FloatContainer:
        """The windows in their places, each shown in its modes."""
        ui = self.ui
        in_input = ui.keys.in_mode("prompt", "running")
        in_question = ui.keys.in_mode("question")
        in_secret = ui.keys.in_mode("secret")
        in_pick = ui.keys.in_mode("pick")
        has_attach = Condition(
            lambda: (
                ui._chat_app is not None
                and bool(ui._chat_app.images.pending or ui._chat_app.images.carried)
            )
        )

        inside = HSplit(
            [
                ConditionalContainer(self.input_window, filter=in_input),
                ConditionalContainer(self.answer_window, filter=in_question),
                ConditionalContainer(self.secret_window, filter=in_secret),
                ConditionalContainer(self.pick_window, filter=in_pick),
                ConditionalContainer(self.attach_window, filter=in_input & has_attach),
            ]
        )
        left, right = box_sides(ui._glyph)
        box = HSplit(
            [
                self.box_top,
                VSplit(
                    [
                        Window(
                            FormattedTextControl([("class:frame", left)]),
                            width=cell_width(left),
                            dont_extend_width=True,
                        ),
                        inside,
                        Window(
                            FormattedTextControl([("class:frame", right)]),
                            width=cell_width(right),
                            dont_extend_width=True,
                        ),
                    ]
                ),
                self.box_bottom,
            ]
        )
        pick_panel = HSplit([_line(ui.dialogs.pick_header), self.pick_list])
        body = HSplit(
            [
                self.transcript_window,
                self.activity_window,
                ConditionalContainer(ui._search_toolbar, filter=is_searching),
                ConditionalContainer(self.question_banner, filter=in_question),
                ConditionalContainer(self.secret_banner, filter=in_secret),
                ConditionalContainer(pick_panel, filter=in_pick),
                box,
                self.status_window,
            ]
        )
        return FloatContainer(
            content=body,
            floats=[
                Float(
                    xcursor=True,
                    ycursor=True,
                    attach_to_window=self.input_window,
                    content=CompletionsMenu(
                        max_height=8,
                        scroll_offset=1,
                        display_arrows=True,
                        extra_filter=ui.keys.in_mode("prompt") & ~is_searching,
                    ),
                )
            ],
        )

    def width(self) -> int:
        return max(self.ui._app.output.get_size().columns, 1)

    def _roles(self, fragments: list[tuple[str, str]]) -> StyleAndTextTuples:
        """(colour roles, text) pieces as prompt_toolkit fragments of this theme."""
        if not self.ui._color:
            return [("", text) for _, text in fragments]
        pt = self.ui._theme.pt
        return [
            (" ".join(pt(role) for role in roles.split("+") if role), text)
            for roles, text in fragments
        ]

    def _snapshot(self) -> StatusSnapshot:
        ui = self.ui
        if ui._chat_app is not None:
            return ui._chat_app.status.snapshot()
        return StatusSnapshot(
            model=ui._fallback_model or "setup",
            workspace_name=ui._workspace.name or str(ui._workspace),
            branch=ui._fallback_branch,
            approval_mode=ui._fallback_approval,
            context_window=0,
            context_pct=0,
        )

    def _status_bar_text(self) -> StyleAndTextTuples:
        return self._roles(status_bar_fragments(self._snapshot(), self.ui._glyph, self.width()))

    def _activity_text(self) -> StyleAndTextTuples:
        """What the turn does (spinner, phase, time, how to stop it) on the left; queued
        messages and how far the view is scrolled up on the right."""
        ui = self.ui
        g = ui._glyph
        dot = g["dot"]
        left = self._turn_text(dot) if ui._turn_active else []
        right: Fragments = []

        def add(*parts: tuple[str, str]) -> None:
            if right:
                right.append(("muted", dot))
            right.extend(parts)

        jobs = ui._chat_app.work.jobs() if ui._chat_app is not None else []
        if jobs:
            job = self._job_text(jobs, left)
            if ui._turn_active:
                right += job  # beside the turn's own line
            else:
                left = [("", " "), *job]
        queued = sum(1 for item in ui._queued_inputs if isinstance(item, tuple))
        if queued and (ui._turn_active or jobs):
            add(("warning", f"{queued} queued"), ("muted", " (esc clears)"))
        below = 0 if ui._transcript.scroll.follow else ui._transcript.scroll.below
        if below > 0:
            add(("warning", f"{g.get('up', '^')} {below} lines below"), ("muted", " (end)"))
        if ui.notice.current is not None and time.monotonic() < ui.notice.current[1]:
            add(("success", ui.notice.current[0]))
        if right:
            used = _cells(left) + _cells(right)
            left.append(("", " " * max(self.width() - used - 1, 1)))
            left += right
        return self._roles(left)

    def _turn_text(self, dot: str) -> Fragments:
        ui = self.ui
        if ui._chat_app is not None:
            phase, elapsed = ui._chat_app.work.activity()
        else:
            phase, elapsed = (ui._turn_status_fn() if ui._turn_status_fn else ""), 0.0
        spin = ui._glyph.get("spin", "|/-\\")
        spinner = spin[int(elapsed * 10) % len(spin)]
        left: Fragments = [("", " "), ("accent", spinner), ("", " ")]
        tail = [("muted", f"  {elapsed:.1f}s{dot}"), ("muted+bold", "esc"), ("muted", " stop")]
        room = self.width() - 6 - _cells(tail) - 24
        left += [("", clip_cells(plain_text(phase), max(room, 10))), *tail]
        return left

    def _job_text(self, jobs: list[tuple[str, float]], left: Fragments) -> Fragments:
        spin = self.ui._glyph.get("spin", "|/-\\")
        what, elapsed = jobs[0]
        more = f" +{len(jobs) - 1}" if len(jobs) > 1 else ""
        used = _cells(left) + 30  # the queue counter's room
        room = min(60, self.width() - used - 12)
        return [
            ("accent", spin[int(elapsed * 10) % len(spin)]),
            ("", " "),
            ("", clip_cells(plain_text(what), max(room, 12))),
            ("muted", f"{more}  {elapsed:.0f}s"),
        ]

    def _box_bottom_text(self) -> StyleAndTextTuples:
        return self._roles(box_bottom(self.width(), self.ui._glyph, key_hints(self.ui._mode)))

    def _question_banner_text(self) -> StyleAndTextTuples:
        ui = self.ui
        dot = ui._glyph["dot"]
        warn = ui._glyph.get("warn", "!")
        if "run it?" in ui.dialogs.question_prompt.lower():
            return [
                (
                    "class:question-bar",
                    f" {warn} Approval required: y run{dot}n deny{dot}a always{dot}esc stop turn",
                )
            ]
        return [("class:question-bar", f" {warn} Input required: enter confirm{dot}esc cancel")]

    def _secret_banner_text(self) -> StyleAndTextTuples:
        dot = self.ui._glyph["dot"]
        return [("class:secret-bar", f" Hidden input (not echoed): enter submit{dot}esc cancel")]

    def _attach_text(self) -> StyleAndTextTuples:
        """The pictures waiting to go with the next message, inside the input box."""
        from karox6.chat_features import picture_chip

        chat = self.ui._chat_app
        pend = [*chat.images.carried, *chat.images.pending] if chat is not None else []
        chips = "  ".join(picture_chip(path, i + 1) for i, path in enumerate(pend))
        return self._roles([("muted", f" {chips}")])

    def _input_line_prefix(self, line_number: int, wrap_count: int) -> StyleAndTextTuples:
        if line_number == 0 and wrap_count == 0:
            return [("class:prompt", self.ui._prompt_text)]
        return [("class:prompt.more", self.ui._more_text)]
