"""Click, type, press, select and scroll in a window."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any

from karox6.desktop.uia_ids import HAS_INVOKE, HAS_SELECTION_ITEM, HAS_TOGGLE, NATIVE_HANDLE
from karox6.tools.base import ToolContext, ToolResult, int_arg, split_keys
from karox6.tools.desktop_act import choose, press_node, set_value
from karox6.tools.desktop_view import DesktopError, Target, has_area, nodes_at, scroll_nodes

if TYPE_CHECKING:
    from karox6.tools.desktop import DesktopTool


class Actions:
    def __init__(self, desktop: DesktopTool) -> None:
        self.desktop = desktop

    async def _own(self, target: Target, handle: Any) -> int:
        """A control's own window, when it really is inside the target: the app reports
        it, and keys must not go to some other window."""
        from karox6.desktop import win

        if not isinstance(handle, int) or not handle:
            return 0
        return handle if await self.desktop._on(win.inside, target.hwnd, handle) else 0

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

    async def click(self, target: Target, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        desktop = self.desktop
        from karox6.desktop import win

        button = "right" if args.get("button") == "right" else "left"
        double = bool(args.get("double"))
        single_left = button == "left" and not double
        node = self._node(target, args)
        if node is not None:
            if blocked := await desktop.consent.payment(node.name, ctx, target.title):
                return blocked
            if single_left and await desktop._on(press_node, desktop._auto, node):
                return ToolResult(await desktop.reader.show(target, f"Clicked {args['ref']}."))
            if not has_area(node):
                raise DesktopError("that control has no place on the screen to click")
            x, y = node.center
            what = str(args["ref"])
        else:
            x, y, what = _screenshot_point(target, args)
            result = await self._press_at(target, ctx, x, y, what, single_left=single_left)
            if result is not None:
                return result
        try:
            await desktop._on(partial(win.click, button=button, double=double), target.hwnd, x, y)
        except OSError as exc:
            raise DesktopError(f"the window did not take the click: {exc}") from exc
        kind = ("double " if double else "") + ("right-click" if button == "right" else "click")
        return ToolResult(await desktop.reader.show(target, f"Sent a {kind} to {what}."))

    async def _press_at(
        self, target: Target, ctx: ToolContext, x: int, y: int, what: str, *, single_left: bool
    ) -> ToolResult | None:
        desktop = self.desktop
        await desktop.reader.read(target)  # what is there now, not at the last look
        hits = nodes_at(target.nodes, x, y)  # a label and its button
        for hit in hits:
            if blocked := await desktop.consent.payment(hit.name, ctx, target.title):
                return blocked
        # A button pressed its own way: some apps (WinForms) ignore a posted click
        # where another window covers theirs on the screen.
        pressable = (HAS_INVOKE, HAS_TOGGLE, HAS_SELECTION_ITEM)
        control = next((h for h in hits if any(h.prop(p) for p in pressable)), None)
        if (
            control is not None
            and single_left
            and await desktop._on(press_node, desktop._auto, control)
        ):
            return ToolResult(await desktop.reader.show(target, f"Clicked {what}."))
        return None

    async def type(self, target: Target, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        desktop = self.desktop
        from karox6.desktop import win

        text = str(args.get("text") if args.get("text") is not None else "")
        node = self._node(target, args)
        # A line break typed into a field is an Enter too.
        enter = bool(args.get("submit")) or "\r" in text or "\n" in text
        if enter and (blocked := await desktop.consent.key(target, node, ctx)):
            return blocked
        said = f"Typed {len(text)} characters"
        replaced = node is not None and await desktop._on(set_value, desktop._auto, node, text)
        handle = 0
        if node is not None:
            handle = await self._own(target, node.prop(NATIVE_HANDLE))
        if not replaced:
            if node is not None and not handle and has_area(node):
                if blocked := await desktop.consent.payment(node.name, ctx, target.title):
                    return blocked  # the click below would press it
                # A control without its own window: a click there gives it the keyboard
                # inside its app (the app is not brought to the front).
                handle = await desktop._on(win.click, target.hwnd, *node.center)
            handle = handle or await desktop._on(win.focus_target, target.hwnd)
            await desktop._on(win.type_text, handle, text)
        else:
            said = f"Set the text of {args['ref']}"
        if args.get("submit"):
            if not handle and node is not None and has_area(node):
                # The text was set without focusing the control: Enter must reach it,
                # not whatever had the keyboard before.
                handle = await desktop._on(win.click, target.hwnd, *node.center)
            handle = handle or await desktop._on(win.focus_target, target.hwnd)
            await desktop._on(win.press, handle, "Enter")
            said += " and pressed Enter"
        return ToolResult(await desktop.reader.show(target, said + "."))

    async def press(self, target: Target, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        desktop = self.desktop
        from karox6.desktop import win

        key = str(args.get("key") or "").strip()
        if not key:
            raise DesktopError("press needs key=, e.g. Enter")
        node = self._node(target, args)
        # Ctrl+Enter reaches some apps as a plain Enter: the last key decides.
        presses = split_keys(key)[1].lower() in ("enter", "return", "space")
        if presses and (blocked := await desktop.consent.key(target, node, ctx)):
            return blocked
        handle = (
            await self._own(target, node.prop(NATIVE_HANDLE)) if node is not None else 0
        ) or await desktop._on(win.focus_target, target.hwnd)
        try:
            await desktop._on(win.press, handle, key)
        except ValueError as exc:
            raise DesktopError(str(exc)) from exc
        note = (
            " (Control/Alt combinations reach some apps only as the plain key: prefer the "
            "menu item)"
            if "+" in key
            else ""
        )
        return ToolResult(await desktop.reader.show(target, f"Pressed {key}{note}."))

    async def select(self, target: Target, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        desktop = self.desktop
        node = self._node(target, args)
        wanted = str(args.get("text") or "").strip()
        if node is None or not wanted:
            raise DesktopError("select needs ref= (the list or combo box) and text= (the option)")
        if blocked := await desktop.consent.payment(wanted, ctx, target.title):
            return blocked
        chosen = await desktop._on(choose, desktop._auto, node, wanted)
        if chosen is None:
            raise DesktopError(f"no option matching {wanted!r} in {args['ref']}")
        return ToolResult(await desktop.reader.show(target, f'Chose "{chosen}".'))

    async def scroll(self, target: Target, args: dict[str, Any]) -> ToolResult:
        desktop = self.desktop
        from karox6.desktop import win

        direction = str(args.get("direction") or "down")
        pages = max(1, min(int_arg(args, "amount", 1), 20))
        node = self._node(target, args)
        nodes = target.nodes or []
        if not await desktop._on(scroll_nodes, desktop._auto, node, nodes, direction, pages):
            area = node or (nodes[0] if nodes else None)
            if area is None or not has_area(area):
                raise DesktopError("nothing to scroll: look at the window first")
            clicks = 3 * pages * (1 if direction == "up" else -1)
            if direction in ("left", "right"):
                raise DesktopError("this control cannot scroll sideways")
            await desktop._on(win.wheel, target.hwnd, *area.center, clicks)
        return ToolResult(await desktop.reader.show(target, f"Scrolled {direction}."))


def _screenshot_point(target: Target, args: dict[str, Any]) -> tuple[int, int, str]:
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
    return x, y, what
