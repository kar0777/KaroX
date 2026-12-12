"""UI Automation: a window's controls as a tree, and acting on them without taking focus.

The whole tree comes from one cross-process call (a cache request over the subtree), so a
window of a few thousand controls reads in tens of milliseconds. Every call runs on one
worker thread, which owns the COM objects.
"""

from __future__ import annotations

import contextlib
import ctypes
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, TypeVar

from karox6.desktop import com
from karox6.desktop.com import GUID, RECT, VARIANT, Com

if sys.platform != "win32":  # pragma: no cover - imported only on Windows
    raise ImportError("UI Automation is Windows-only")  # (mypy elsewhere skips the rest)

CLSID_CUIAUTOMATION8 = "{E22AD333-B25F-460C-83D0-0581107395C9}"
CLSID_CUIAUTOMATION = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
IID_IUIAUTOMATION2 = "{34723AFF-0C9D-49D0-9896-7AB52DF8CD8A}"
IID_IUIAUTOMATION = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"

# IUIAutomation(2) methods
ELEMENT_FROM_HANDLE_BUILD_CACHE = 10
CONTROL_VIEW_CONDITION = 18
CREATE_CACHE_REQUEST = 20
SET_AUTO_SET_FOCUS = 59
SET_CONNECTION_TIMEOUT = 61
SET_TRANSACTION_TIMEOUT = 63
# IUIAutomationCacheRequest
ADD_PROPERTY = 3
SET_TREE_SCOPE = 7
SET_TREE_FILTER = 9
# IUIAutomationElement
BUILD_UPDATED_CACHE = 9
GET_CACHED_PROPERTY_VALUE = 12
GET_CURRENT_PATTERN_AS = 14
GET_CACHED_CHILDREN = 19
CACHED_BOUNDING_RECTANGLE = 75
# IUIAutomationElementArray
ARRAY_LENGTH, ARRAY_ELEMENT = 3, 4
TREE_SCOPE_SUBTREE = 7

RUNTIME_ID, BOUNDS, CONTROL_TYPE, NAME = 30000, 30001, 30003, 30005
HAS_FOCUS, IS_ENABLED, IS_PASSWORD = 30008, 30010, 30019
NATIVE_HANDLE, IS_OFFSCREEN = 30020, 30022
HAS_EXPAND, HAS_INVOKE, HAS_RANGE, HAS_SCROLL = 30028, 30031, 30033, 30034
HAS_SELECTION_ITEM, HAS_TEXT, HAS_TOGGLE, HAS_VALUE = 30036, 30040, 30041, 30043
TEXT = -1  # not a UIA property: the visible text of a document, read separately
VALUE, VALUE_READ_ONLY, RANGE_VALUE = 30045, 30046, 30047
EXPAND_STATE, IS_SELECTED, TOGGLE_STATE = 30070, 30079, 30086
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

PATTERNS = {  # pattern id, interface id
    "invoke": (10000, "{FB377FBE-8EA6-46D5-9C73-6499642D3059}"),
    "value": (10002, "{A94CD8B1-0844-4CD6-9D2D-640537AB39E9}"),
    "range": (10003, "{59213F4F-7346-49E5-B120-80555987A148}"),
    "scroll": (10004, "{88F4D42A-E881-459D-A77C-73BBBB7E02DC}"),
    "expand": (10005, "{619BE086-1F4E-4EE4-BAFA-210128738730}"),
    "select": (10010, "{A8EFA66A-0FDA-421A-9194-38021F3578EA}"),
    "toggle": (10015, "{94CF8058-9B8D-4AB9-8BFD-4CD0A33C8C70}"),
    "scroll_item": (10017, "{B488300F-D015-4F19-9C29-BB595E3645EF}"),
    "legacy": (10018, "{828055AD-355B-4435-86D5-3B51C14A9B1B}"),
    "text": (10014, "{32EBA289-3583-42C9-9C59-3B6D9A1E9B6A}"),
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

CLOSE_TIMEOUT_S = 5.0
MAX_ELEMENTS = 5000
MAX_TEXTS = 4  # documents whose text is read per window
MAX_TEXT_CHILDREN = 50
TEXT_CHARS = 20_000
# TextPattern / range methods
GET_VISIBLE_RANGES, DOCUMENT_RANGE, RANGE_GET_TEXT = 6, 7, 12
UIA_TIMEOUT_MS = 4000

T = TypeVar("T")


class UIAError(Exception):
    """An automation call that cannot be done; the message is meant for the model."""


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


class Automation:
    """The UI Automation client, on its own thread."""

    def __init__(self) -> None:
        self._pool = ThreadPoolExecutor(1, "karox-uia", initializer=_start_thread)
        self._auto: Com | None = None
        self._request: Com | None = None

    def run(self, work: Callable[..., T], *args: Any) -> T:
        """Run ``work`` on the automation thread and wait for it (call from a worker
        thread, e.g. via asyncio.to_thread)."""
        return self._pool.submit(work, *args).result()

    def close(self) -> None:
        def release() -> None:
            for obj in (self._request, self._auto):
                if obj:
                    obj.release()
            self._request = self._auto = None

        # A provider stuck in a call holds the thread: do not hang the exit on it.
        with contextlib.suppress(TimeoutError):
            self._pool.submit(release).result(timeout=CLOSE_TIMEOUT_S)
        self._pool.shutdown(wait=False)

    # -- on the automation thread --------------------------------------------------

    def _client(self) -> tuple[Com, Com]:
        if self._auto is None:
            try:
                auto = com.create(CLSID_CUIAUTOMATION8, IID_IUIAUTOMATION2)
            except OSError as exc:
                raise UIAError(f"UI Automation is unavailable ({_hresult(exc)})") from exc
            try:
                # Pattern calls must not bring the target to the front: without this
                # switch there is no desktop tool rather than one that steals focus.
                auto.call(SET_AUTO_SET_FOCUS, 0, types=(ctypes.c_int,))
                auto.call(SET_CONNECTION_TIMEOUT, UIA_TIMEOUT_MS, types=(ctypes.c_uint,))
                auto.call(SET_TRANSACTION_TIMEOUT, UIA_TIMEOUT_MS, types=(ctypes.c_uint,))
            except OSError as exc:
                auto.release()
                raise UIAError(f"UI Automation cannot be set up ({_hresult(exc)})") from exc
            self._auto = auto
        if self._request is None:
            request = self._auto.get(CREATE_CACHE_REQUEST)
            if request is None:
                raise UIAError("UI Automation gave no cache request")
            for prop in PROPERTIES:
                request.call(ADD_PROPERTY, prop, types=(ctypes.c_int,))
            request.call(SET_TREE_SCOPE, TREE_SCOPE_SUBTREE, types=(ctypes.c_int,))
            control_view = self._auto.get(CONTROL_VIEW_CONDITION)
            if control_view:
                request.call(SET_TREE_FILTER, control_view.ptr)
                control_view.release()
            self._request = request
        return self._auto, self._request

    def tree(self, hwnd: int) -> Node:
        auto, request = self._client()
        try:
            root = auto.get(
                ELEMENT_FROM_HANDLE_BUILD_CACHE,
                hwnd,
                request.ptr,
                types=(ctypes.c_void_p, ctypes.c_void_p),
            )
        except OSError as exc:
            raise UIAError(f"the window did not answer UI Automation ({_hresult(exc)})") from exc
        if root is None:
            raise UIAError("the window has no UI Automation element")
        top = _build(root)
        self._texts(top)
        return top

    def _texts(self, top: Node) -> None:
        """Documents and terminals keep their text out of the tree: read what they show."""
        found = 0
        for node in top.walk():
            if found >= MAX_TEXTS:
                break
            if not node.props.get(HAS_TEXT) or node.props.get(VALUE):
                continue
            if not node.children and node.name:
                continue  # a label: its name is its text
            if len(node.walk()) > MAX_TEXT_CHILDREN:
                continue  # a web page: its controls carry the text, with refs
            text = self.text(node)
            if text.strip():
                node.props[TEXT] = text
                found += 1

    def text(self, node: Node, *, whole: bool = False) -> str:
        """The text on screen (``whole``: all of it), at most TEXT_CHARS."""
        pattern = self.pattern(node, "text")
        if pattern is None:
            return ""
        parts: list[str] = []
        ranges: list[Com] = []
        try:
            if whole:
                found = pattern.get(DOCUMENT_RANGE)
                ranges = [found] if found else []
            else:
                ranges = _array(pattern.get(GET_VISIBLE_RANGES))
            for text_range in ranges:
                out = ctypes.c_void_p()
                text_range.call(
                    RANGE_GET_TEXT,
                    TEXT_CHARS,
                    ctypes.byref(out),
                    types=(ctypes.c_int, ctypes.c_void_p),
                )
                parts.append(com.take_bstr(out.value))
        except OSError:
            pass  # a document that stopped answering: no text rather than no window
        finally:
            for text_range in ranges:
                text_range.release()
            pattern.release()
        return "\n".join(parts)[:TEXT_CHARS]

    def subtree(self, node: Node) -> Node:
        """A fresh read of ``node`` and what is under it now (an opened list, a submenu)."""
        _auto, request = self._client()
        try:
            fresh = node.element.get(BUILD_UPDATED_CACHE, request.ptr)
        except OSError as exc:
            raise UIAError(f"could not read the control ({_hresult(exc)})") from exc
        if fresh is None:
            raise UIAError("the control is gone")
        return _build(fresh)

    def pattern(self, node: Node, name: str) -> Com | None:
        pattern_id, iid = PATTERNS[name]
        guid = GUID.parse(iid)
        try:
            return node.element.get(
                GET_CURRENT_PATTERN_AS,
                pattern_id,
                ctypes.byref(guid),
                types=(ctypes.c_int, ctypes.c_void_p),
            )
        except OSError:
            return None

    def act(
        self, node: Node, name: str, method: int, *args: Any, types: tuple[Any, ...] = ()
    ) -> bool:
        """Call one pattern method; False when the control has no such pattern."""
        pattern = self.pattern(node, name)
        if pattern is None:
            return False
        try:
            pattern.call(method, *args, types=types)
        except OSError as exc:
            raise UIAError(f"the control refused it ({_hresult(exc)})") from exc
        finally:
            pattern.release()
        return True


def _start_thread() -> None:
    """COM, and physical pixels: rectangles then match screenshots on every monitor."""
    com.initialize()
    user32 = ctypes.WinDLL("user32")
    setter = getattr(user32, "SetThreadDpiAwarenessContext", None)
    if setter is not None:
        setter.argtypes = [ctypes.c_void_p]
        setter.restype = ctypes.c_void_p
        setter(ctypes.c_void_p(-4)) or setter(ctypes.c_void_p(-3))  # per-monitor v2, v1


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
    rect = RECT()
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
