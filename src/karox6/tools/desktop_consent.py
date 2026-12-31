"""What the user is asked first: controlling a window, spending money."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from karox6.desktop.uia_ids import HAS_FOCUS, HAS_INVOKE
from karox6.tools.base import PAYMENT, ApprovalRequest, ToolContext, ToolResult
from karox6.tools.desktop_view import Target

if TYPE_CHECKING:
    from karox6.tools.desktop import DesktopTool


class Consent:
    def __init__(self, desktop: DesktopTool) -> None:
        self.desktop = desktop
        self.allowed: set[tuple[int, int]] = set()  # (window, process)
        self.paying: set[str] = set()  # purchases the user allowed for this one action

    async def window(self, target: Target, ctx: ToolContext) -> ToolResult | None:
        if (target.hwnd, target.pid) in self.allowed:
            return None
        app = f" ({target.app})" if target.app else ""
        request = ApprovalRequest(
            tool=self.desktop.name,
            summary=f'control the window "{target.title}"{app}',
            rule="desktop-control",
            reason="clicks and typing there act as the user in that app",
        )
        if await ctx.approve(request):
            self.allowed.add((target.hwnd, target.pid))
            return None
        return ToolResult(
            f'Not done: controlling the window "{target.title}"{app} needs the user\'s '
            "permission. Ask them first; reading it (look, screenshot) needs none.",
            is_error=True,
            meta={"blocked_rule": request.rule},
        )

    async def payment(self, name: str, ctx: ToolContext, where: str = "") -> ToolResult | None:
        if name in self.paying or not PAYMENT.search(name):
            return None
        request = ApprovalRequest(
            tool=self.desktop.name,
            summary=f'press "{name}"' + (f' in "{where}"' if where else ""),
            rule="desktop-payment",
            reason="it may spend money or commit to a purchase or subscription",
        )
        if await ctx.approve(request):
            self.paying.add(name)
            return None
        return ToolResult(
            f'Not done: "{name}" may spend money or commit to a purchase. Ask the user '
            "to confirm it or to do it themselves.",
            is_error=True,
            meta={"blocked_rule": request.rule},
        )

    async def key(self, target: Target, node: Any, ctx: ToolContext) -> ToolResult | None:
        """Enter and Space press the focused button (or a form's default one)."""
        if not target.nodes:  # nothing read yet (only a screenshot): read it now
            await self.desktop.reader.read(target)
        candidates = [node] if node is not None else []
        candidates += [n for n in target.nodes if n.prop(HAS_FOCUS)]
        candidates += [n for n in target.nodes if n.kind == "button" and n.prop(HAS_INVOKE)]
        for candidate in candidates:
            if blocked := await self.payment(candidate.name, ctx, target.title):
                return blocked
        return None
