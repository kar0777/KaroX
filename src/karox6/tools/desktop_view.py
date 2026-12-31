"""A window as text: its controls, one per line, with their values."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from karox6.desktop.uia_ids import (
    EXPAND_STATE,
    HAS_EXPAND,
    HAS_FOCUS,
    HAS_INVOKE,
    HAS_SCROLL,
    HAS_SELECTION_ITEM,
    HAS_TOGGLE,
    HAS_VALUE,
    IS_ENABLED,
    IS_OFFSCREEN,
    IS_PASSWORD,
    IS_SELECTED,
    RANGE_VALUE,
    TEXT,
    TOGGLE_STATE,
    VALUE,
    VALUE_READ_ONLY,
)

FRAME_ONLY = 12  # elements in a Store app window that shows nothing but its frame
FRAME_PATIENCE_S = 8.0  # a starting Store app fills in within this
SUSPENDED = (
    "Windows keeps this Store app suspended in the background, and waiting, clicking or "
    "restarting it will not wake it. Stop using this window: tell the user to switch to it "
    "once, then go on."
)
VALUE_CHARS = 120
TEXT_LINES = 40  # of a long text field's content, unless full=true
TERMINAL_LINES = 80  # the last lines a document or terminal shows
LINE_WIDTH = 140
SKIPPED = {"scrollbar", "thumb", "separator", "titlebar", "tooltip"}
INTERACTIVE = {
    "button",
    "checkbox",
    "combobox",
    "textbox",
    "link",
    "item",
    "menuitem",
    "radio",
    "slider",
    "spinner",
    "tab",
    "treeitem",
    "splitbutton",
    "row",
    "headeritem",
}


class DesktopError(Exception):
    """An action that cannot be done; the message is meant for the model."""


@dataclass(slots=True)
class Target:
    """A window the model works with, and what it saw of it last."""

    hwnd: int
    title: str
    app: str
    pid: int
    lines: list[str] = field(default_factory=list)
    header: str = ""
    nodes: list[Any] = field(default_factory=list)  # the latest tree, for refs
    by_ref: dict[str, Any] = field(default_factory=dict)
    refs: dict[Any, str] = field(default_factory=dict)  # a control's key -> its ref
    next_ref: int = 1
    shot: tuple[int, int, int, int, int] | None = None  # left, top, w, h, image width
    frame_since: float | None = None  # when a Store app first showed only its frame


def stuck(target: Target) -> bool:
    """A Store app has shown only its frame for longer than one that is starting would."""
    since = target.frame_since
    return since is not None and time.monotonic() - since >= FRAME_PATIENCE_S


def scroll_nodes(auto: Any, node: Any, nodes: list[Any], direction: str, pages: int) -> bool:
    """Scroll with the Scroll pattern: the given control, else the biggest scrollable one."""
    candidates = [node] if node is not None else []
    if node is None:
        candidates = sorted(
            (n for n in nodes if n.prop(HAS_SCROLL) and has_area(n)),
            key=lambda n: -(n.rect[2] - n.rect[0]) * (n.rect[3] - n.rect[1]),
        )[:1]
    if not candidates or not candidates[0].prop(HAS_SCROLL):
        return False
    large_decrement, no_amount, large_increment = 0, 2, 3
    step = large_increment if direction in ("down", "right") else large_decrement
    horizontal = step if direction in ("left", "right") else no_amount
    vertical = step if direction in ("up", "down") else no_amount
    import ctypes

    for _ in range(pages):
        auto.act(candidates[0], "scroll", 3, horizontal, vertical, types=(ctypes.c_int,) * 2)
    return True


def nodes_at(nodes: list[Any], x: int, y: int) -> list[Any]:
    """What a click at screen point (x, y) hits: the smallest control there, then every
    control around it that acts on a click (a button holding a price label), inner first."""
    inside = [
        n
        for n in nodes
        if has_area(n) and n.rect[0] <= x < n.rect[2] and n.rect[1] <= y < n.rect[3]
    ]
    inside.reverse()  # of two the same size, the inner one was read last
    inside.sort(key=lambda n: (n.rect[2] - n.rect[0]) * (n.rect[3] - n.rect[1]))
    acting = (HAS_INVOKE, HAS_TOGGLE, HAS_SELECTION_ITEM, HAS_EXPAND)
    return inside[:1] + [n for n in inside[1:] if any(n.prop(p) for p in acting)]


def has_area(node: Any) -> bool:
    left, top, right, bottom = node.rect
    return bool(right > left and bottom > top)


def _keys(root: Any) -> dict[int, Any]:
    """A key per control that stays the same between reads: its runtime id, else its
    place in the tree (some controls get a new runtime id on every read)."""
    keys: dict[int, Any] = {id(root): ("r", root.rid) if root.rid else ("root",)}
    stack = [root]
    while stack:
        node = stack.pop()
        seen: dict[tuple[str, str], int] = {}
        for child in node.children:
            twin = (child.kind, child.name)
            seen[twin] = seen.get(twin, 0) + 1
            keys[id(child)] = ("r", child.rid) if child.rid else (keys[id(node)], *twin, seen[twin])
            stack.append(child)
    return keys


def _ref(target: Target, node: Any, key: Any) -> str:
    ref = target.refs.get(key)
    if ref is None:
        ref = f"e{target.next_ref}"
        target.next_ref += 1
        target.refs[key] = ref
    target.by_ref[ref] = node
    return ref


def _quote(text: str, limit: int = VALUE_CHARS) -> str:
    text = " ".join(text.split())
    return '"' + (text if len(text) <= limit else text[: limit - 1] + "…") + '"'


def _token(target: Target, node: Any, key: Any, *, full: bool) -> tuple[str, list[str]]:
    """The control as one token, and the lines of a long text it holds."""
    ref = _ref(target, node, key)
    kind = node.kind
    token = f"[{ref}] {kind}"
    if node.name:
        token += f" {_quote(node.name)}"
    value, extra = _control_value(node, kind, full)
    token += value
    states = _control_states(node, kind)
    if states:
        token += " " + " ".join(states)
    return token, extra


def _control_value(node: Any, kind: str, full: bool) -> tuple[str, list[str]]:
    value = node.prop(VALUE)
    if node.prop(IS_PASSWORD):
        return " (password)", []
    if isinstance(value, str) and value and value != node.name:
        rows = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if kind in ("textbox", "document") and (len(rows) > 1 or len(value) > VALUE_CHARS):
            shown = rows if full else rows[:TEXT_LINES]
            extra = [row.rstrip() for row in shown]
            if len(shown) < len(rows):
                extra.append(f"({len(rows) - len(shown)} more lines: full=true)")
            return f" ({len(value)} chars):", extra
        return f" = {_quote(value)}", []
    if isinstance(node.prop(RANGE_VALUE), float) and kind in ("slider", "progressbar", "spinner"):
        return f" = {node.prop(RANGE_VALUE):g}", []
    return "", []


def _control_states(node: Any, kind: str) -> list[str]:
    states = []
    if node.prop(IS_ENABLED) is False:
        states.append("disabled")
    toggle = node.prop(TOGGLE_STATE)
    if toggle == 1:
        states.append("checked")
    elif toggle == 2:
        states.append("mixed")
    if node.prop(IS_SELECTED) and kind not in ("tab",):
        states.append("selected")
    elif node.prop(IS_SELECTED):
        states.append("open")
    expand = node.prop(EXPAND_STATE)
    if expand == 1:
        states.append("expanded")
    elif expand == 0 and kind in ("combobox", "treeitem", "menuitem", "splitbutton"):
        states.append("collapsed")
    if node.prop(HAS_FOCUS) and kind in ("textbox", "document", "combobox"):
        states.append("focused")
    return states


def _interactive(node: Any) -> bool:
    if node.kind in INTERACTIVE:
        return True
    return any(node.prop(p) for p in (HAS_INVOKE, HAS_TOGGLE, HAS_SELECTION_ITEM)) or (
        node.kind in ("document", "custom")
        and node.prop(HAS_VALUE)
        and not node.prop(VALUE_READ_ONLY)
    )


def _skip_child(node: Any, child: Any, named: set[str], full: bool) -> bool:
    if child.kind in SKIPPED or (child.prop(IS_OFFSCREEN) and not full):
        return True
    if node.kind == "combobox" and child.kind == "button":
        return True
    if child.kind == "text" and child.name in named and not child.children:
        return True  # the label of a field next to it: the field carries its name
    # An item's own button: the item is the same control.
    return bool(node.name == child.name and not child.children and _interactive(node))


def render(root: Any, target: Target, *, full: bool) -> list[str]:
    """One line per group of controls, indented under named containers."""
    target.by_ref = {}
    keys = _keys(root)
    lines: list[str] = []

    def emit(depth: int, parts: list[str]) -> None:
        line = ""
        for part in parts:
            if line and len(line) + len(part) + 2 > LINE_WIDTH:
                lines.append("  " * depth + line)
                line = ""
            line = f"{line}  {part}" if line else part
        if line:
            lines.append("  " * depth + line)
        parts.clear()

    def document(child: Any, text: str, depth: int) -> None:
        if _interactive(child):
            head = _token(target, child, keys[id(child)], full=full)[0] + ":"
        else:
            head = f"{child.kind} {_quote(child.name)}:" if child.name else ""
        if head:
            lines.append("  " * depth + head)
        indent = "  " * (depth + bool(head))
        lines.extend(indent + row for row in _text_lines(text, full=full))

    def emit_control(child: Any, depth: int, parts: list[str]) -> bool:
        """Return whether the control has its own block for children."""
        token, extra = _token(target, child, keys[id(child)], full=full)
        below = [c for c in child.children if c.name != child.name or c.children]
        if extra or below:
            emit(depth, parts)
            lines.append("  " * depth + token)
            lines.extend("  " * (depth + 1) + row for row in extra)
            return True
        parts.append(token)
        return False

    def label(child: Any, parent_name: str, parts: list[str]) -> None:
        if child.name and child.name != parent_name:
            parts.append(
                child.name if child.kind == "text" else f"{child.kind} {_quote(child.name)}"
            )

    def visit(node: Any, depth: int, parent_name: str) -> None:
        parts: list[str] = []
        named = {c.name for c in node.children if c.name and _interactive(c)}
        for child in node.children:
            if _skip_child(node, child, named, full):
                continue
            if text := child.prop(TEXT):
                emit(depth, parts)
                document(child, text, depth)
            elif _interactive(child):
                if emit_control(child, depth, parts):
                    visit(child, depth + 1, child.name)
            elif child.kind == "text" or (not child.children and child.name):
                label(child, parent_name, parts)
            elif child.name and child.name != parent_name and child.kind not in ("pane", "custom"):
                emit(depth, parts)
                lines.append("  " * depth + f"{child.kind} {_quote(child.name)}:")
                visit(child, depth + 1, child.name)
            elif child.children:  # an unnamed wrapper: its contents belong to this level
                emit(depth, parts)
                visit(child, depth, parent_name)
        emit(depth, parts)

    visit(root, 0, root.name)
    return lines


def _text_lines(text: str, *, full: bool) -> list[str]:
    """A document's text as lines: trailing spaces and runs of blank lines dropped."""
    rows: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        row = raw.rstrip()
        if row or (rows and rows[-1]):
            rows.append(row)
    while rows and not rows[-1]:
        rows.pop()
    return rows if full else rows[-TERMINAL_LINES:]


def clip(lines: list[str], cap: int) -> str:
    out: list[str] = []
    size = 0
    for index, line in enumerate(lines):
        if size + len(line) > cap:
            rest = len(lines) - index
            out.append(f"({rest} more lines: look find=... or full=true)")
            break
        out.append(line)
        size += len(line) + 1
    return "\n".join(out)
