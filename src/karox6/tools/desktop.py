"""``desktop``: use the apps on the user's Windows desktop the way the browser tool uses
pages: read a window as text with refs, click, type, choose, scroll; screenshots on demand.

Text comes from UI Automation (what screen readers use), so most apps read as compact
lines instead of pixels. Actions go through the controls' own automation patterns
(Invoke, Toggle, Value, ...) or messages posted to the window: the user's pointer and
keyboard focus are never taken, and the window is never brought to the front.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from karox6.tools.base import ApprovalRequest, ToolContext, ToolResult, split_keys
from karox6.tools.web import _diff, _int

LOOK_CHARS = 6000
FULL_CHARS = 40_000
VALUE_CHARS = 120
TEXT_LINES = 40  # of a long text field's content, unless full=true
TERMINAL_LINES = 80  # the last lines a document or terminal shows
DIFF_SHARE = 0.6
ACTION_TIMEOUT_S = 30
MAX_WAIT_MS = 20_000  # wait plus the reading after it fit the timeout
SETTLE_S = 2.0
SHOT_WIDTH = 1280
FRAME_ONLY = 12  # elements in a Store app window that shows nothing but its frame
FRAME_PATIENCE_S = 8.0  # a starting Store app fills in within this
SUSPENDED = (
    "Windows keeps this Store app suspended in the background, and waiting, clicking or "
    "restarting it will not wake it. Stop using this window: tell the user to switch to it "
    "once, then go on."
)
LINE_WIDTH = 140
ACTIONS = (
    "windows",
    "look",
    "screenshot",
    "click",
    "type",
    "press",
    "select",
    "scroll",
    "wait",
    "close",
)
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
_PAYMENT = re.compile(
    r"\b(buy|pay|purchase|checkout|check out|place (an )?order|order now|subscribe|"
    r"confirm (and )?pay|donate)\b|оплат|купить|заказать|оформить заказ|подписаться",
    re.IGNORECASE,
)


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


class DesktopTool:
    name = "desktop"
    description = (
        "Use apps on the user's Windows desktop: read a window as text with a ref per "
        'control ([e5] button "Save"), click, type, press keys, choose from lists, scroll; '
        "a screenshot when the look matters. Works in the background: the user's mouse and "
        "keyboard are never taken and windows are not brought to the front. Start with "
        "action=windows, then look at one. After an action you get only what changed. "
        "Controlling a window is asked once per window."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(ACTIONS),
                "description": "windows: list them; look: read a window as text (the "
                "default window is the one used last); screenshot: an image of it; "
                "click/type/press/select/scroll act on it; wait: let it work, then show "
                "changes; close: ask the window to close",
            },
            "window": {
                "type": "string",
                "description": "w3 from the window list, or part of a title",
            },
            "ref": {"type": "string", "description": "a control's ref from look, e.g. e12"},
            "x": {"type": "integer", "description": "click: x in the latest screenshot"},
            "y": {"type": "integer", "description": "click: y in the latest screenshot"},
            "text": {
                "type": "string",
                "description": "type: the text (replaces a field's text when ref is "
                "given); select: the option",
            },
            "submit": {"type": "boolean", "description": "type: press Enter after"},
            "key": {"type": "string", "description": "press: e.g. Enter, Tab, Escape, F5"},
            "button": {"type": "string", "enum": ["left", "right"]},
            "double": {"type": "boolean", "description": "click: a double click"},
            "direction": {"type": "string", "enum": ["down", "up", "left", "right"]},
            "amount": {"type": "integer", "description": "scroll: pages (default 1)"},
            "find": {"type": "string", "description": "look: only lines containing this"},
            "full": {"type": "boolean", "description": "look: everything, also off-screen"},
            "ms": {"type": "integer", "description": "wait: milliseconds (max 20000)"},
        },
        "required": ["action"],
    }
    read_only = False

    def __init__(self, *, screenshots: bool = True) -> None:
        self.screenshots = screenshots  # off: the user keeps pictures of the screen private
        self._auto: Any = None
        self._lock: asyncio.Lock | None = None
        self._targets: dict[int, Target] = {}
        self._listed: dict[str, int] = {}
        self._current: int | None = None
        self._allowed: set[tuple[int, int]] = set()  # (window, process)
        self._paying: set[str] = set()  # purchases the user allowed for this one action

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            self._paying.clear()
            try:
                return await self._run(args, ctx)
            except DesktopError as exc:
                return _error(str(exc))
            except TimeoutError:
                return _error(
                    f"the window did not answer within {ACTION_TIMEOUT_S} s; the action may "
                    "still happen: look before trying again"
                )

    async def close(self) -> None:
        if self._auto is not None:
            auto, self._auto = self._auto, None
            nodes = [node for target in self._targets.values() for node in target.nodes]
            await asyncio.to_thread(auto.close, nodes)
            self._targets.clear()

    # -- plumbing ----------------------------------------------------------------------

    async def _on(self, work: Any, *args: Any) -> Any:
        """Run on the automation thread (it owns the COM objects and is DPI-aware). The
        time limit is here, not around a whole action: that may wait for the user."""
        if self._auto is None:
            from karox6.desktop.uia import Automation

            self._auto = Automation()
        done = asyncio.to_thread(self._auto.run, work, *args)
        return await asyncio.wait_for(done, ACTION_TIMEOUT_S)

    async def _run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        action = str(args.get("action") or "")
        if action == "windows":
            return ToolResult(await self._windows())
        target = await self._target(str(args.get("window") or "").strip())
        if action == "look":
            text = await self._show(
                target,
                "",
                whole=True,
                find=str(args.get("find") or ""),
                full=bool(args.get("full")),
            )
            return ToolResult(text)
        if action == "screenshot":
            if not self.screenshots:
                return _error("screenshots are turned off here; read the window with look")
            return await self._screenshot(target)
        if action == "wait":
            await asyncio.sleep(min(max(_int(args, "ms", 1000), 0), MAX_WAIT_MS) / 1000)
            return ToolResult(await self._show(target, "Waited."), is_error=_stuck(target))
        if action not in ACTIONS:
            raise DesktopError(f"unknown action {action!r}; use one of: {', '.join(ACTIONS)}")
        if action != "close" and _stuck(target):
            await self._read(target)  # the user may have brought it back meanwhile
            if _stuck(target):
                return _error(f'"{target.title}" is suspended: {SUSPENDED}')
        if blocked := await self._permission(target, ctx):
            return blocked
        if action == "close":
            from karox6.desktop import win

            await self._on(win.close_window, target.hwnd)
            await asyncio.sleep(0.4)
            return ToolResult(await self._show(target, "Asked the window to close."))
        if action == "click":
            return await self._click(target, args, ctx)
        if action == "type":
            return await self._type(target, args, ctx)
        if action == "press":
            return await self._press(target, args, ctx)
        if action == "select":
            return await self._select(target, args, ctx)
        return await self._scroll(target, args)

    async def _windows(self) -> str:
        from karox6.tools import screen

        def listing() -> list[tuple[Any, int, str]]:
            from karox6.desktop import win

            found = []
            for window in screen._win_windows():
                if window.width < 40 or window.height < 20:
                    continue
                pid, app = win.process_of(window.hwnd)
                found.append((window, pid, app))
            return found

        rows = await self._on(listing)
        if not rows:
            return "No visible windows with a title."
        self._listed = {}
        lines = []
        for index, (window, _pid, app) in enumerate(rows, 1):
            key = f"w{index}"
            self._listed[key] = window.hwnd
            state = " minimized" if window.minimized else ""
            mark = "*" if window.hwnd == self._current else " "
            lines.append(
                f'{mark}[{key}] "{window.title}" {app or "?"} {window.width}x{window.height}{state}'
            )
        return "Windows, topmost first:\n" + "\n".join(lines)

    async def _target(self, query: str) -> Target:
        from karox6.desktop import win

        hwnd: int | None = None
        if query:
            if re.fullmatch(r"w\d+", query, re.IGNORECASE):
                if not self._listed:
                    await self._windows()
                hwnd = self._listed.get(query.lower())
                if hwnd is None:
                    raise DesktopError(f"no window {query}: list them with action=windows")
            else:
                from karox6.tools import screen

                try:
                    window, _count = screen._find(await self._on(screen._win_windows), query)
                except screen.ScreenError as exc:
                    raise DesktopError(str(exc)) from exc
                hwnd = window.hwnd
        elif self._current is not None:
            hwnd = self._current
        else:
            raise DesktopError("which window? give window= (list them with action=windows)")
        if not await self._on(win.alive, hwnd):
            if hwnd in self._targets:
                await self._forget(self._targets[hwnd])
            raise DesktopError("that window is closed: list the windows again")
        pid, app = await self._on(win.process_of, hwnd)
        known = self._targets.get(hwnd)
        if known is not None and known.pid != pid:
            await self._forget(known)
        if hwnd not in self._targets:
            self._targets[hwnd] = Target(hwnd, await self._on(win.title_of, hwnd), app, pid)
        self._current = hwnd
        return self._targets[hwnd]

    async def _forget(self, target: Target) -> None:
        self._targets.pop(target.hwnd, None)
        self._allowed.discard((target.hwnd, target.pid))
        if self._current == target.hwnd:
            self._current = None
        if self._auto is not None and target.nodes:
            from karox6.desktop.uia import release

            nodes, target.nodes = target.nodes, []
            await self._on(release, nodes)

    async def _permission(self, target: Target, ctx: ToolContext) -> ToolResult | None:
        if (target.hwnd, target.pid) in self._allowed:
            return None
        app = f" ({target.app})" if target.app else ""
        request = ApprovalRequest(
            tool=self.name,
            summary=f'control the window "{target.title}"{app}',
            rule="desktop-control",
            reason="clicks and typing there act as the user in that app",
        )
        if await ctx.approve(request):
            self._allowed.add((target.hwnd, target.pid))
            return None
        return ToolResult(
            f'Not done: controlling the window "{target.title}"{app} needs the user\'s '
            "permission. Ask them first; reading it (look, screenshot) needs none.",
            is_error=True,
            meta={"blocked_rule": request.rule},
        )

    async def _payment(self, name: str, ctx: ToolContext, where: str = "") -> ToolResult | None:
        if name in self._paying or not _PAYMENT.search(name):
            return None
        request = ApprovalRequest(
            tool=self.name,
            summary=f'press "{name}"' + (f' in "{where}"' if where else ""),
            rule="desktop-payment",
            reason="it may spend money or commit to a purchase or subscription",
        )
        if await ctx.approve(request):
            self._paying.add(name)
            return None
        return ToolResult(
            f'Not done: "{name}" may spend money or commit to a purchase. Ask the user '
            "to confirm it or to do it themselves.",
            is_error=True,
            meta={"blocked_rule": request.rule},
        )

    async def _key_gate(self, target: Target, node: Any, ctx: ToolContext) -> ToolResult | None:
        """Enter and Space press the focused button (or a form's default one)."""
        if not target.nodes:  # nothing read yet (only a screenshot): read it now
            await self._read(target)
        candidates = [node] if node is not None else []
        candidates += [n for n in target.nodes if n.prop(_HAS_FOCUS)]
        candidates += [n for n in target.nodes if n.kind == "button" and n.prop(_HAS_INVOKE)]
        for candidate in candidates:
            if blocked := await self._payment(candidate.name, ctx, target.title):
                return blocked
        return None

    async def _own(self, target: Target, handle: Any) -> int:
        """A control's own window, when it really is inside the target: the app reports
        it, and keys must not go to some other window."""
        from karox6.desktop import win

        if not isinstance(handle, int) or not handle:
            return 0
        return handle if await self._on(win.inside, target.hwnd, handle) else 0

    def _node(self, target: Target, args: dict[str, Any]) -> Any:
        ref = str(args.get("ref") or "").strip().strip("[]")
        if not ref:
            return None
        if ref.isdigit():
            ref = f"e{ref}"
        node = target.by_ref.get(ref)
        if node is None:
            raise DesktopError(
                f"no control {ref} in the latest look at this window: look again for current refs"
            )
        return node

    # -- actions -----------------------------------------------------------------------

    async def _click(self, target: Target, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        from karox6.desktop import win

        button = "right" if args.get("button") == "right" else "left"
        double = bool(args.get("double"))
        node = self._node(target, args)
        if node is not None:
            if blocked := await self._payment(node.name, ctx, target.title):
                return blocked
            if button == "left" and not double and await self._on(_press_node, self._auto, node):
                return ToolResult(await self._show(target, f"Clicked {args['ref']}."))
            if not _has_area(node):
                raise DesktopError("that control has no place on the screen to click")
            x, y = node.center
            what = str(args["ref"])
        else:
            if not isinstance(args.get("x"), int) or not isinstance(args.get("y"), int):
                raise DesktopError("click needs ref= or x= and y= (from a screenshot)")
            if target.shot is None:
                raise DesktopError("x and y need a screenshot of this window first")
            left, top, width, height, image_width = target.shot
            scale = width / image_width
            x, y = left + round(args["x"] * scale), top + round(args["y"] * scale)
            if not (left <= x < left + width and top <= y < top + height):
                raise DesktopError("that point is outside the window")
            what = f"({args['x']}, {args['y']})"
            if not target.nodes:  # nothing read yet (only a screenshot): read it now
                await self._read(target)
            hits = _nodes_at(target.nodes, x, y)  # a label and its button
            for hit in hits:
                if blocked := await self._payment(hit.name, ctx, target.title):
                    return blocked
            # A button pressed its own way: some apps (WinForms) ignore a posted click
            # where another window covers theirs on the screen.
            pressable = (_HAS_INVOKE, _HAS_TOGGLE, _HAS_SELECTION_ITEM)
            control = next((h for h in hits if any(h.prop(p) for p in pressable)), None)
            if (
                control is not None
                and button == "left"
                and not double
                and await self._on(_press_node, self._auto, control)
            ):
                return ToolResult(await self._show(target, f"Clicked {what}."))
        try:
            await self._on(partial(win.click, button=button, double=double), target.hwnd, x, y)
        except OSError as exc:
            raise DesktopError(f"the window did not take the click: {exc}") from exc
        kind = ("double " if double else "") + ("right-click" if button == "right" else "click")
        return ToolResult(await self._show(target, f"Sent a {kind} to {what}."))

    async def _type(self, target: Target, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        from karox6.desktop import win

        text = str(args.get("text") if args.get("text") is not None else "")
        node = self._node(target, args)
        # A line break typed into a field is an Enter too.
        enter = bool(args.get("submit")) or "\r" in text or "\n" in text
        if enter and (blocked := await self._key_gate(target, node, ctx)):
            return blocked
        said = f"Typed {len(text)} characters"
        replaced = node is not None and await self._on(_set_value, self._auto, node, text)
        handle = 0
        if node is not None:
            handle = await self._own(target, node.prop(_NATIVE))
        if not replaced:
            if node is not None and not handle and _has_area(node):
                if blocked := await self._payment(node.name, ctx, target.title):
                    return blocked  # the click below would press it
                # A control without its own window: a click there gives it the keyboard
                # inside its app (the app is not brought to the front).
                handle = await self._on(win.click, target.hwnd, *node.center)
            handle = handle or await self._on(win.focus_target, target.hwnd)
            await self._on(win.type_text, handle, text)
        else:
            said = f"Set the text of {args['ref']}"
        if args.get("submit"):
            if not handle and node is not None and _has_area(node):
                # The text was set without focusing the control: Enter must reach it,
                # not whatever had the keyboard before.
                handle = await self._on(win.click, target.hwnd, *node.center)
            handle = handle or await self._on(win.focus_target, target.hwnd)
            await self._on(win.press, handle, "Enter")
            said += " and pressed Enter"
        return ToolResult(await self._show(target, said + "."))

    async def _press(self, target: Target, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        from karox6.desktop import win

        key = str(args.get("key") or "").strip()
        if not key:
            raise DesktopError("press needs key=, e.g. Enter")
        node = self._node(target, args)
        # Ctrl+Enter reaches some apps as a plain Enter: the last key decides.
        presses = split_keys(key)[1].lower() in ("enter", "return", "space")
        if presses and (blocked := await self._key_gate(target, node, ctx)):
            return blocked
        handle = (
            await self._own(target, node.prop(_NATIVE)) if node is not None else 0
        ) or await self._on(win.focus_target, target.hwnd)
        try:
            await self._on(win.press, handle, key)
        except ValueError as exc:
            raise DesktopError(str(exc)) from exc
        note = (
            " (Control/Alt combinations reach some apps only as the plain key: prefer the "
            "menu item)"
            if "+" in key
            else ""
        )
        return ToolResult(await self._show(target, f"Pressed {key}{note}."))

    async def _select(self, target: Target, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        node = self._node(target, args)
        wanted = str(args.get("text") or "").strip()
        if node is None or not wanted:
            raise DesktopError("select needs ref= (the list or combo box) and text= (the option)")
        if blocked := await self._payment(wanted, ctx, target.title):
            return blocked
        chosen = await self._on(_choose, self._auto, node, wanted)
        if chosen is None:
            raise DesktopError(f"no option matching {wanted!r} in {args['ref']}")
        return ToolResult(await self._show(target, f'Chose "{chosen}".'))

    async def _scroll(self, target: Target, args: dict[str, Any]) -> ToolResult:
        from karox6.desktop import win

        direction = str(args.get("direction") or "down")
        pages = max(1, min(_int(args, "amount", 1), 20))
        node = self._node(target, args)
        nodes = target.nodes or []
        if not await self._on(_scroll_nodes, self._auto, node, nodes, direction, pages):
            area = node or (nodes[0] if nodes else None)
            if area is None or not _has_area(area):
                raise DesktopError("nothing to scroll: look at the window first")
            clicks = 3 * pages * (1 if direction == "up" else -1)
            if direction in ("left", "right"):
                raise DesktopError("this control cannot scroll sideways")
            await self._on(win.wheel, target.hwnd, *area.center, clicks)
        return ToolResult(await self._show(target, f"Scrolled {direction}."))

    async def _screenshot(self, target: Target) -> ToolResult:
        from karox6.tools import screen

        try:
            shot, window = await self._on(screen.capture_handle, target.hwnd, SHOT_WIDTH)
        except screen.ScreenError as exc:
            raise DesktopError(str(exc)) from exc
        target.shot = (window.left, window.top, window.width, window.height, shot.width)
        return ToolResult(
            f'Screenshot of "{target.title}": {shot.width}x{shot.height} px (the window is '
            f"{window.width}x{window.height}); give click x and y in this image's pixels.",
            meta={"image_png": shot.png},
        )

    # -- reading -----------------------------------------------------------------------

    async def _read(self, target: Target, *, full: bool = False) -> tuple[str, list[str]]:
        from karox6.desktop import uia, win

        if await self._on(win.hung, target.hwnd):
            raise DesktopError(f'"{target.title}" is not responding; wait and look again')
        try:
            root = await self._on(self._swap_tree, target)
        except uia.UIAError as exc:
            raise DesktopError(str(exc)) from exc
        target.title = root.name or target.title
        lines = _render(root, target, full=full)
        if target.app.lower() == "applicationframehost.exe" and len(target.nodes) <= FRAME_ONLY:
            target.frame_since = target.frame_since or time.monotonic()
            if not _stuck(target):
                lines.append(
                    "(This Store app shows only its frame: Windows suspends such apps while "
                    "they are in the background, or it is still starting. Wait a few seconds "
                    "and look again.)"
                )
            else:
                lines.append(f"(Still only the frame: {SUSPENDED})")
        else:
            target.frame_since = None
        size = f"{root.rect[2] - root.rect[0]}x{root.rect[3] - root.rect[1]}"
        app = f" {target.app}" if target.app else ""
        return f'Window: "{target.title}"{app} {size}', lines

    def _swap_tree(self, target: Target) -> Any:
        """On the automation thread: the new tree replaces the old one, which is
        released, even when the call that asked has given up waiting."""
        from karox6.desktop.uia import release

        root = self._auto.tree(target.hwnd)
        old, target.nodes = target.nodes, root.walk()
        # Refs point into the old tree until the new one is rendered: none, should the
        # caller have given up before that.
        target.by_ref = {}
        release(old)
        return root

    async def _show(
        self,
        target: Target,
        said: str,
        *,
        whole: bool = False,
        find: str = "",
        full: bool = False,
    ) -> str:
        """``said``, then the window: whole on a look, else what changed since last. An
        action may well have closed the window: that is an outcome, not an error."""
        from karox6.desktop import win

        before = target.lines
        try:
            if whole:
                header, lines = await self._read(target, full=full)
            else:
                header, lines = await self._settled(target)
        except DesktopError:
            if not said or await self._on(win.alive, target.hwnd):
                raise
            await self._forget(target)
            return f'{said}\nThe window "{target.title}" is closed.'
        target.lines = lines
        parts = [said] if said else []
        if header != target.header or whole:
            parts.append(header)
            target.header = header
        if find:
            wanted = find.casefold()
            hits = [line for line in lines if wanted in line.casefold()]
            parts.append("\n".join(hits) if hits else f"(no line contains {find!r})")
            return "\n".join(parts)
        changed = _diff(before, lines) if before and not whole else None
        cap = FULL_CHARS if full else LOOK_CHARS
        if changed is None or len("\n".join(changed)) > DIFF_SHARE * len("\n".join(lines)):
            parts.append(_clip(lines, cap) if lines else "(the window shows no controls)")
        elif changed:
            parts.append(_clip(changed, cap))
        else:
            parts.append("No change in the window.")
        if _stuck(target) and lines and lines[-1] not in parts[-1]:
            parts.append(lines[-1])  # a suspended app: repeat why nothing happens
        return "\n".join(parts)

    async def _settled(self, target: Target) -> tuple[str, list[str]]:
        """The window once the app has reacted: two reads that agree."""
        await asyncio.sleep(0.1)
        header, lines = await self._read(target)
        waited = 0.1
        while waited < SETTLE_S:
            await asyncio.sleep(0.2)
            waited += 0.2
            header, again = await self._read(target)
            if again == lines:
                break
            lines = again
        return header, lines


def _stuck(target: Target) -> bool:
    """A Store app has shown only its frame for longer than one that is starting would."""
    since = target.frame_since
    return since is not None and time.monotonic() - since >= FRAME_PATIENCE_S


# -- on the automation thread ------------------------------------------------------------

_NATIVE = 30020
_HAS_EXPAND, _HAS_INVOKE, _HAS_SCROLL = 30028, 30031, 30034
_HAS_SELECTION_ITEM, _HAS_TOGGLE, _HAS_VALUE = 30036, 30041, 30043
_VALUE, _READ_ONLY, _RANGE = 30045, 30046, 30047
_EXPAND_STATE, _SELECTED, _TOGGLE_STATE = 30070, 30079, 30086
_HAS_FOCUS, _ENABLED, _PASSWORD, _OFFSCREEN = 30008, 30010, 30019, 30022
_TEXT = -1  # the text a document or terminal shows (uia.TEXT)


def _press_node(auto: Any, node: Any) -> bool:
    """A left click done the control's own way; False when it has none."""
    if node.prop(_HAS_INVOKE) and auto.act(node, "invoke", 3):
        return True
    if node.prop(_HAS_TOGGLE) and auto.act(node, "toggle", 3):
        return True
    if node.prop(_HAS_SELECTION_ITEM) and auto.act(node, "select", 3):
        return True
    if node.prop(_HAS_EXPAND):
        expanded = node.prop(_EXPAND_STATE) == 1
        return bool(auto.act(node, "expand", 4 if expanded else 3))
    return False


def _set_value(auto: Any, node: Any, text: str) -> bool:
    from karox6.desktop import com

    if not node.prop(_HAS_VALUE) or node.prop(_READ_ONLY):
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
    from karox6.desktop import uia

    low = wanted.casefold()

    def pick(options: list[Any]) -> Any:
        items = [o for o in options if o.prop(_HAS_SELECTION_ITEM) and o.name]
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
            value = fresh.prop(_VALUE)
        finally:
            uia.release(fresh.walk())
        if isinstance(value, str) and value.casefold() == low:
            return value
        return None
    if not node.prop(_HAS_EXPAND) or node.prop(_NATIVE):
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
        uia.release(opened.walk())


def _scroll_nodes(auto: Any, node: Any, nodes: list[Any], direction: str, pages: int) -> bool:
    """Scroll with the Scroll pattern: the given control, else the biggest scrollable one."""
    candidates = [node] if node is not None else []
    if node is None:
        candidates = sorted(
            (n for n in nodes if n.prop(_HAS_SCROLL) and _has_area(n)),
            key=lambda n: -(n.rect[2] - n.rect[0]) * (n.rect[3] - n.rect[1]),
        )[:1]
    if not candidates or not candidates[0].prop(_HAS_SCROLL):
        return False
    large_decrement, no_amount, large_increment = 0, 2, 3
    step = large_increment if direction in ("down", "right") else large_decrement
    horizontal = step if direction in ("left", "right") else no_amount
    vertical = step if direction in ("up", "down") else no_amount
    import ctypes

    for _ in range(pages):
        auto.act(candidates[0], "scroll", 3, horizontal, vertical, types=(ctypes.c_int,) * 2)
    return True


# -- text ----------------------------------------------------------------------------------


def _nodes_at(nodes: list[Any], x: int, y: int) -> list[Any]:
    """What a click at screen point (x, y) hits: the smallest control there, then every
    control around it that acts on a click (a button holding a price label), inner first."""
    inside = [
        n
        for n in nodes
        if _has_area(n) and n.rect[0] <= x < n.rect[2] and n.rect[1] <= y < n.rect[3]
    ]
    inside.reverse()  # of two the same size, the inner one was read last
    inside.sort(key=lambda n: (n.rect[2] - n.rect[0]) * (n.rect[3] - n.rect[1]))
    acting = (_HAS_INVOKE, _HAS_TOGGLE, _HAS_SELECTION_ITEM, _HAS_EXPAND)
    return inside[:1] + [n for n in inside[1:] if any(n.prop(p) for p in acting)]


def _has_area(node: Any) -> bool:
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
    extra: list[str] = []
    value = node.prop(_VALUE)
    if node.prop(_PASSWORD):
        token += " (password)"
    elif isinstance(value, str) and value and value != node.name:
        rows = value.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if kind in ("textbox", "document") and (len(rows) > 1 or len(value) > VALUE_CHARS):
            shown = rows if full else rows[:TEXT_LINES]
            token += f" ({len(value)} chars):"
            extra = [row.rstrip() for row in shown]
            if len(shown) < len(rows):
                extra.append(f"({len(rows) - len(shown)} more lines: full=true)")
        else:
            token += f" = {_quote(value)}"
    elif isinstance(node.prop(_RANGE), float) and kind in ("slider", "progressbar", "spinner"):
        token += f" = {node.prop(_RANGE):g}"
    states = []
    if node.prop(_ENABLED) is False:
        states.append("disabled")
    toggle = node.prop(_TOGGLE_STATE)
    if toggle == 1:
        states.append("checked")
    elif toggle == 2:
        states.append("mixed")
    if node.prop(_SELECTED) and kind not in ("tab",):
        states.append("selected")
    elif node.prop(_SELECTED):
        states.append("open")
    expand = node.prop(_EXPAND_STATE)
    if expand == 1:
        states.append("expanded")
    elif expand == 0 and kind in ("combobox", "treeitem", "menuitem", "splitbutton"):
        states.append("collapsed")
    if node.prop(_HAS_FOCUS) and kind in ("textbox", "document", "combobox"):
        states.append("focused")
    if states:
        token += " " + " ".join(states)
    return token, extra


def _interactive(node: Any) -> bool:
    if node.kind in INTERACTIVE:
        return True
    return any(node.prop(p) for p in (_HAS_INVOKE, _HAS_TOGGLE, _HAS_SELECTION_ITEM)) or (
        node.kind in ("document", "custom") and node.prop(_HAS_VALUE) and not node.prop(_READ_ONLY)
    )


def _render(root: Any, target: Target, *, full: bool) -> list[str]:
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

    def visit(node: Any, depth: int, parent_name: str) -> None:
        parts: list[str] = []
        named = {c.name for c in node.children if c.name and _interactive(c)}
        for child in node.children:
            if child.kind in SKIPPED or (child.prop(_OFFSCREEN) and not full):
                continue
            if node.kind == "combobox" and child.kind == "button":
                continue
            if child.kind == "text" and child.name in named and not child.children:
                continue  # the label of a field next to it: the field carries its name
            if node.name == child.name and not child.children and _interactive(node):
                continue  # an item's own button: the item is the same control
            if text := child.prop(_TEXT):
                emit(depth, parts)
                if _interactive(child):
                    head = _token(target, child, keys[id(child)], full=full)[0] + ":"
                else:
                    head = f"{child.kind} {_quote(child.name)}:" if child.name else ""
                if head:
                    lines.append("  " * depth + head)
                indent = "  " * (depth + bool(head))
                lines.extend(indent + row for row in _text_lines(text, full=full))
                continue
            if _interactive(child):
                token, extra = _token(target, child, keys[id(child)], full=full)
                below = [c for c in child.children if c.name != child.name or c.children]
                if extra or below:
                    emit(depth, parts)
                    lines.append("  " * depth + token)
                    lines.extend("  " * (depth + 1) + row for row in extra)
                    visit(child, depth + 1, child.name)
                else:
                    parts.append(token)
            elif child.kind == "text" or (not child.children and child.name):
                if child.name and child.name != parent_name:
                    parts.append(
                        child.name if child.kind == "text" else f"{child.kind} {_quote(child.name)}"
                    )
            elif child.name and child.name != parent_name and child.kind not in ("pane", "custom"):
                emit(depth, parts)
                lines.append("  " * depth + f"{child.kind} {_quote(child.name)}:")
                visit(child, depth + 1, child.name)
            else:  # an unnamed wrapper: its contents belong to this level
                visit_inline = child.children
                if visit_inline:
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


def _clip(lines: list[str], cap: int) -> str:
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


def _error(text: str) -> ToolResult:
    return ToolResult(f"Error: {text}", is_error=True)
