"""The element tree UI Automation hands over, as plain nodes."""

from __future__ import annotations

import contextlib
import ctypes
import sys
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Any

from karox6.desktop import com
from karox6.desktop.com import VARIANT, Com
from karox6.desktop.uia_ids import (
    ARRAY_ELEMENT,
    ARRAY_LENGTH,
    BOUNDS,
    CONTROL_TYPE,
    EXPAND_STATE,
    HAS_EXPAND,
    HAS_FOCUS,
    HAS_INVOKE,
    HAS_RANGE,
    HAS_SCROLL,
    HAS_SELECTION_ITEM,
    HAS_TEXT,
    HAS_TOGGLE,
    HAS_VALUE,
    IS_ENABLED,
    IS_OFFSCREEN,
    IS_PASSWORD,
    IS_SELECTED,
    NAME,
    NATIVE_HANDLE,
    RANGE_VALUE,
    RUNTIME_ID,
    TOGGLE_STATE,
    VALUE,
    VALUE_READ_ONLY,
)

if sys.platform != "win32":  # pragma: no cover - imported only on Windows
    raise ImportError("UI Automation is Windows-only")  # (mypy elsewhere skips the rest)

GET_CACHED_PROPERTY_VALUE = 12
GET_CACHED_CHILDREN = 19
CACHED_BOUNDING_RECTANGLE = 75
PROPERTIES = (
    RUNTIME_ID,
    BOUNDS,
    CONTROL_TYPE,
    NAME,
    HAS_FOCUS,
    IS_ENABLED,
    IS_PASSWORD,
    NATIVE_HANDLE,
    IS_OFFSCREEN,
    HAS_EXPAND,
    HAS_INVOKE,
    HAS_RANGE,
    HAS_SCROLL,
    HAS_SELECTION_ITEM,
    HAS_TOGGLE,
    HAS_VALUE,
    HAS_TEXT,
    VALUE,
    VALUE_READ_ONLY,
    RANGE_VALUE,
    EXPAND_STATE,
    IS_SELECTED,
    TOGGLE_STATE,
)
# Pattern properties are meaningless (defaults) unless the control has the pattern.
DEPENDS = {
    HAS_VALUE: (VALUE, VALUE_READ_ONLY),
    HAS_RANGE: (RANGE_VALUE,),
    HAS_EXPAND: (EXPAND_STATE,),
    HAS_SELECTION_ITEM: (IS_SELECTED,),
    HAS_TOGGLE: (TOGGLE_STATE,),
}
KINDS = {  # control type id -> the role shown to the model
    50000: "button",
    50001: "calendar",
    50002: "checkbox",
    50003: "combobox",
    50004: "textbox",
    50005: "link",
    50006: "image",
    50007: "item",
    50008: "list",
    50009: "menu",
    50010: "menubar",
    50011: "menuitem",
    50012: "progressbar",
    50013: "radio",
    50014: "scrollbar",
    50015: "slider",
    50016: "spinner",
    50017: "statusbar",
    50018: "tabs",
    50019: "tab",
    50020: "text",
    50021: "toolbar",
    50022: "tooltip",
    50023: "tree",
    50024: "treeitem",
    50025: "custom",
    50026: "group",
    50027: "thumb",
    50028: "grid",
    50029: "row",
    50030: "document",
    50031: "splitbutton",
    50032: "window",
    50033: "pane",
    50034: "header",
    50035: "headeritem",
    50036: "table",
    50037: "titlebar",
    50038: "separator",
    50039: "zoom",
    50040: "appbar",
}
MAX_ELEMENTS = 5000


@dataclass(slots=True, eq=False)
class Node:
    element: Com
    rid: tuple[int, ...]
    kind: str
    name: str
    rect: tuple[int, int, int, int]  # screen pixels: left, top, right, bottom
    props: dict[int, Any]
    children: list[Node] = field(default_factory=list)

    def prop(self, key: int) -> Any:
        return self.props.get(key)

    @property
    def center(self) -> tuple[int, int]:
        left, top, right, bottom = self.rect
        return (left + right) // 2, (top + bottom) // 2

    def walk(self) -> list[Node]:
        found, stack = [], [self]
        while stack:
            node = stack.pop()
            found.append(node)
            stack.extend(reversed(node.children))
        return found


def release(nodes: list[Node]) -> None:
    for node in nodes:
        node.element.release()


def _build(root: Com) -> Node:
    top = _node(root)
    count = 1
    stack = [top]
    while stack:
        node = stack.pop()
        for child in _children(node.element):
            if count >= MAX_ELEMENTS:
                child.release()
                continue
            count += 1
            kid = _node(child)
            node.children.append(kid)
            stack.append(kid)
    return top


def _node(element: Com) -> Node:
    props = {prop: _cached(element, prop) for prop in PROPERTIES if prop != BOUNDS}
    rect = wintypes.RECT()
    with contextlib.suppress(OSError):
        element.call(CACHED_BOUNDING_RECTANGLE, ctypes.byref(rect))
    props = clean(props)
    kind = props[CONTROL_TYPE]
    return Node(
        element=element,
        rid=props.pop(RUNTIME_ID) or (),
        kind=KINDS.get(kind, "custom") if isinstance(kind, int) else "custom",
        name=" ".join(str(props.pop(NAME) or "").split()),
        rect=(rect.left, rect.top, rect.right, rect.bottom),
        props=props,
    )


def clean(props: dict[int, Any]) -> dict[int, Any]:
    """Pattern properties only where the control has the pattern: without it UIA
    reports defaults (a ToggleState of "indeterminate" on every button)."""
    for needs, values in DEPENDS.items():
        if not props.get(needs):
            for value in values:
                props[value] = None
    return props


def _cached(element: Com, prop: int) -> Any:
    variant = VARIANT()
    try:
        element.call(
            GET_CACHED_PROPERTY_VALUE,
            prop,
            ctypes.byref(variant),
            types=(ctypes.c_int, ctypes.c_void_p),
        )
    except OSError:
        return None
    return com.take_variant(variant)


def _children(element: Com) -> list[Com]:
    try:
        found = element.get(GET_CACHED_CHILDREN)
    except OSError:
        return []
    return _array(found)


def _array(found: Com | None) -> list[Com]:
    if found is None:
        return []
    try:
        length = ctypes.c_int()
        found.call(ARRAY_LENGTH, ctypes.byref(length))
        items: list[Com] = []
        try:
            for index in range(length.value):
                item = found.get(ARRAY_ELEMENT, index, types=(ctypes.c_int,))
                if item:
                    items.append(item)
        except OSError:
            for item in items:  # none of them leaks when one fails
                item.release()
            raise
        return items
    finally:
        found.release()


def _hresult(exc: OSError) -> str:
    code = (exc.winerror or 0) & 0xFFFFFFFF
    known = {
        0x80040201: "the control is gone",
        0x80131505: "the window timed out",
        0x80040200: "the control is disabled",
        0x80070005: "access denied: the app runs as administrator",
    }
    return known.get(code, f"0x{code:08X}")
