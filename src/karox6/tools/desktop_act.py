"""Act on a control the way UI Automation offers, without taking focus."""

from __future__ import annotations

import contextlib
from typing import Any

from karox6.desktop.uia_ids import (
    EXPAND_STATE,
    HAS_EXPAND,
    HAS_INVOKE,
    HAS_SELECTION_ITEM,
    HAS_TOGGLE,
    HAS_VALUE,
    NATIVE_HANDLE,
    VALUE,
    VALUE_READ_ONLY,
)


def _press_node(auto: Any, node: Any) -> bool:
    """A left click done the control's own way; False when it has none."""
    if node.prop(HAS_INVOKE) and auto.act(node, "invoke", 3):
        return True
    if node.prop(HAS_TOGGLE) and auto.act(node, "toggle", 3):
        return True
    if node.prop(HAS_SELECTION_ITEM) and auto.act(node, "select", 3):
        return True
    if node.prop(HAS_EXPAND):
        expanded = node.prop(EXPAND_STATE) == 1
        return bool(auto.act(node, "expand", 4 if expanded else 3))
    return False


def _set_value(auto: Any, node: Any, text: str) -> bool:
    from karox6.desktop import com

    if not node.prop(HAS_VALUE) or node.prop(VALUE_READ_ONLY):
        return False
    value = com.bstr(text)
    try:
        return bool(auto.act(node, "value", 3, value))
    finally:
        com.free_bstr(value)


def _choose(auto: Any, node: Any, wanted: str) -> str | None:
    """Pick an option the control's own way: an item that can be selected, else the
    combo box's value, else open its list. A Win32 drop-down is never opened: open in a
    background window, it holds the app in a loop that answers nothing until closed."""
    from karox6.desktop import uia, uia_nodes

    low = wanted.casefold()

    def pick(options: list[Any]) -> Any:
        items = [o for o in options if o.prop(HAS_SELECTION_ITEM) and o.name]
        return next((o for o in items if o.name.casefold() == low), None) or next(
            (o for o in items if low in o.name.casefold()), None
        )

    choice = pick(node.walk()[1:])
    if choice is not None:
        auto.act(choice, "select", 3)
        return str(choice.name)
    if node.kind == "combobox" and _set_value(auto, node, wanted):
        fresh = auto.subtree(node)
        try:
            value = fresh.prop(VALUE)
        finally:
            uia_nodes.release(fresh.walk())
        if isinstance(value, str) and value.casefold() == low:
            return value
        return None
    if not node.prop(HAS_EXPAND) or node.prop(NATIVE_HANDLE):
        return None
    auto.act(node, "expand", 3)
    opened = auto.subtree(node)
    try:
        choice = pick(opened.walk()[1:])
        if choice is None:
            return None
        auto.act(choice, "select", 3)
        return str(choice.name)
    finally:
        with contextlib.suppress(uia.UIAError):  # it may close by itself on a choice
            auto.act(node, "expand", 4)
        uia_nodes.release(opened.walk())
