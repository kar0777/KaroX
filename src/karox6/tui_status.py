"""The status bar, the input box's frame and the key hints."""

from __future__ import annotations

from dataclasses import dataclass

from karox6.tui_text import BOX_ASCII, BOX_FANCY, Fragments, cell_width, clip_cells, plain_text


@dataclass(frozen=True, slots=True)
class StatusSnapshot:
    """Current chat metadata displayed by the full-screen status bar."""

    model: str
    workspace_name: str
    branch: str
    approval_mode: str
    context_window: int
    context_pct: int
    cost_usd: float | None = None
    turn_s: float | None = None  # the running or the last turn (None: none yet)
    update: str = ""
    effort: str = ""  # explicit reasoning effort (empty: the provider default)
    effort_default: str = ""  # that default ("default": KaroX does not know which it is)


def status_bar_fragments(snap: StatusSnapshot, glyph: dict[str, str], width: int) -> Fragments:
    """The status bar as (role, text) pieces that fill exactly ``width`` cells: model
    and its effort, project (branch) and a newer version on the left; context fill, cost,
    the turn's time and the approval mode on the right. On a narrow terminal the least
    telling parts go first (cost, time, the branch, the project, the fill gauge, the
    context), then the model name is cut: the model, an effort you chose and the approval
    mode always stay. Level -1 also has the word "effort"."""
    dot = glyph["dot"]
    model = plain_text(snap.model) or "setup"
    effort = plain_text(snap.effort)
    project = plain_text(snap.workspace_name)
    branch = plain_text(snap.branch)
    bar = glyph.get("bar", "") if len(glyph.get("bar", "")) == 2 else "#-"
    full, empty = bar[0], bar[1]
    pct = max(0, min(snap.context_pct, 100))
    filled = round(pct / 20) if pct < 100 else 5
    gauge_role = "success" if pct < 60 else "warning" if pct < 85 else "error"
    mode_role = {"allow": "warning", "deny": "error"}.get(snap.approval_mode, "")
    cost = f"${snap.cost_usd:.2f}" if snap.cost_usd is not None else ""
    turn = f"{snap.turn_s:.1f}s" if snap.turn_s is not None else ""

    def model_and_project(level: int, clip: int) -> Fragments:
        left: Fragments = [("", " "), ("accent+bold", clip_cells(model, clip) if clip else model)]
        if level < 0 and (effort or snap.effort_default):
            left.append(("muted", f"{dot}effort {effort or snap.effort_default}"))
        elif effort:
            left.append(("muted", f"{dot}{effort}"))
        elif level < 3 and snap.effort_default not in ("", "default"):
            left.append(("muted", f"{dot}{snap.effort_default}"))
        if level < 4 and project:
            shown = f"{project} ({branch})" if level < 3 and branch else project
            left.append(("muted", f"{dot}{shown}"))
        if snap.update and level < 5:
            left += [("muted", dot), ("warning", f"{glyph.get('up', '^')} {snap.update} /update")]
        return left

    def build(level: int, clip: int = 0) -> tuple[Fragments, Fragments]:
        left = model_and_project(level, clip)
        right: Fragments = []
        if snap.context_window and level < 6:
            right.append(("muted", "ctx "))
            if level < 5:
                right += [(gauge_role, full * filled), ("subtle", empty * (5 - filled)), ("", " ")]
            right += [("", f"{pct}%"), ("muted", dot)]
        if cost and level < 1:
            right += [("", cost), ("muted", dot)]
        if turn and level < 2:
            right += [("muted", turn), ("muted", dot)]
        if level < 3:
            right.append(("muted", "approvals "))
        right += [(mode_role, snap.approval_mode), ("", " ")]
        return left, right

    def cells(fragments: Fragments) -> int:
        return sum(cell_width(text) for _, text in fragments)

    left: Fragments = []
    right: Fragments = []
    for level in range(-1, 7):
        left, right = build(level)
        if cells(left) + cells(right) + 1 <= width:
            break
    else:
        effort_cells = cell_width(f"{dot}{effort}") if effort else 0
        spare = width - cells(right) - 2 - effort_cells
        left, right = build(6, clip=max(spare, 1))
    gap = max(width - cells(left) - cells(right), 1)
    return [*left, ("", " " * gap), *right]


def key_hints(mode: str) -> list[tuple[str, str]]:
    """The keys worth knowing right now, for the frame of the input box."""
    if mode == "running":  # "esc stop" is on the activity line right above
        return [("enter", "queue a message"), ("/", "commands"), ("ctrl+o", "tool output")]
    if mode == "question":
        return [("enter", "answer"), ("esc", "cancel")]
    if mode == "secret":
        return [("enter", "submit"), ("esc", "cancel")]
    if mode == "pick":
        return [("enter", "choose"), ("esc", "cancel")]
    return [
        ("enter", "send"),
        ("alt+enter", "new line"),
        ("/", "commands"),
        ("@", "files"),
        ("ctrl+o", "tool output"),
    ]


def box_top(width: int, glyph: dict[str, str]) -> Fragments:
    tl, tr, _bl, _br, h, _v = BOX_FANCY if glyph.get("box") == "fancy" else BOX_ASCII
    return [("subtle", tl + h * max(width - 2, 0) + tr)]


def box_bottom(width: int, glyph: dict[str, str], hints: list[tuple[str, str]]) -> Fragments:
    """The lower edge of the input box with ``hints`` (key, what) set into it on the
    right; hints that do not fit are left out from the end."""
    _tl, _tr, bl, br, h, _v = BOX_FANCY if glyph.get("box") == "fancy" else BOX_ASCII
    dot = glyph["dot"]
    shown = list(hints)
    while shown:
        text = dot.join(f"{k} {w}" for k, w in shown)
        if cell_width(text) + 6 <= width:
            break
        shown.pop()
    if not shown:
        return [("subtle", bl + h * max(width - 2, 0) + br)]
    middle: Fragments = [("", " ")]
    for i, (key, what) in enumerate(shown):
        if i:
            middle.append(("subtle", dot))
        middle += [("muted", key), ("subtle", f" {what}")]
    middle.append(("", " "))
    used = sum(cell_width(t) for _, t in middle)
    fill = max(width - used - 3, 0)
    return [("subtle", bl + h * fill), *middle, ("subtle", h + br)]


def box_sides(glyph: dict[str, str]) -> tuple[str, str]:
    v = (BOX_FANCY if glyph.get("box") == "fancy" else BOX_ASCII)[5]
    return v + " ", " " + v
