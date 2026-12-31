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
from typing import Any, TypeVar

from karox6.desktop import com
from karox6.desktop.com import GUID, Com
from karox6.desktop.uia_ids import (
    ADD_PROPERTY,
    BUILD_UPDATED_CACHE,
    CLSID_CUIAUTOMATION8,
    CONTROL_VIEW_CONDITION,
    CREATE_CACHE_REQUEST,
    ELEMENT_FROM_HANDLE_BUILD_CACHE,
    GET_CURRENT_PATTERN_AS,
    GET_VISIBLE_RANGES,
    HAS_TEXT,
    IID_IUIAUTOMATION2,
    PATTERNS,
    RANGE_GET_TEXT,
    SET_AUTO_SET_FOCUS,
    SET_CONNECTION_TIMEOUT,
    SET_TRANSACTION_TIMEOUT,
    SET_TREE_FILTER,
    SET_TREE_SCOPE,
    TEXT,
    TREE_SCOPE_SUBTREE,
    VALUE,
)
from karox6.desktop.uia_nodes import PROPERTIES, Node, _array, _build, _hresult, release

if sys.platform != "win32":  # pragma: no cover - imported only on Windows
    raise ImportError("UI Automation is Windows-only")  # (mypy elsewhere skips the rest)


CLOSE_TIMEOUT_S = 5.0
MAX_TEXTS = 4  # documents whose text is read per window
MAX_TEXT_CHILDREN = 50
TEXT_CHARS = 20_000
UIA_TIMEOUT_MS = 4000

T = TypeVar("T")


class UIAError(Exception):
    """An automation call that cannot be done; the message is meant for the model."""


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

    def close(self, nodes: list[Node]) -> None:
        def clean_up() -> None:
            release(nodes)
            for obj in (self._request, self._auto):
                if obj:
                    obj.release()
            self._request = self._auto = None

        # A provider stuck in a call holds the thread: do not hang the exit on it.
        with contextlib.suppress(TimeoutError):
            self._pool.submit(clean_up).result(timeout=CLOSE_TIMEOUT_S)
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

    def text(self, node: Node) -> str:
        """The text on screen, at most TEXT_CHARS."""
        pattern = self.pattern(node, "text")
        if pattern is None:
            return ""
        parts: list[str] = []
        ranges: list[Com] = []
        try:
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
