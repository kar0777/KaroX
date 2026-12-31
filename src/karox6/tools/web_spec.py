"""What the model is told of the ``browser`` tool: its actions, arguments and their names."""

from __future__ import annotations

from typing import Any

ACTIONS = (
    "open",
    "snapshot",
    "click",
    "type",
    "press",
    "select",
    "hover",
    "drag",
    "steps",
    "scroll",
    "screenshot",
    "back",
    "forward",
    "reload",
    "wait",
    "tabs",
    "tab",
    "close_tab",
    "js",
    "console",
    "dialog",
    "upload",
    "show",
    "hide",
    "close",
)
# Need no page, or bring one themselves.
PAGELESS = (
    *("open", "tabs", "tab", "close_tab", "back", "forward", "reload"),
    *("dialog", "show", "hide", "close"),
)
# Other names models give an action or an argument.
_MEANT_ACTIONS = {"key": "press", "goto": "open", "navigate": "open", "evaluate": "js"}
_MEANT_ARGS = {"from_ref": "ref", "from_x": "x", "from_y": "y"}
# Not single page actions: they do not go into a list of steps.
NOT_STEPS = ("steps", "show", "hide", "close")

DESCRIPTION = (
    "Use a real web browser (the installed Chrome/Edge, KaroX's own profile: logins "
    "persist). action=open url=... loads a page (http(s), or a workspace .html path); "
    "every page comes back as text, one line per block, with refs for what you can use: "
    '[e5] button "Sign in", [e9] textbox "Email". Act by ref: click, type (text=..., '
    "submit=true presses Enter), select (text=option), hover, upload (paths=[...]); press "
    "key=Enter|Escape|Control+A; scroll direction=down. After an action you get only "
    "what changed on the page. snapshot re-reads it (find=word filters lines, full=true "
    "for all of it); screenshot when the look matters (ref= for one element, full=true "
    "for the page; then click/hover x,y in its pixels for canvas or unlabeled spots). "
    "drag moves the pressed mouse from ref (or x,y) to to_ref (or to_x,to_y). These are "
    "real mouse and key events, unlike events a script makes: use them to check a page "
    "you built. steps=[{action:..., ...}, ...] runs up to 40 actions in one call, e.g. "
    "open, click, type, press, drag and js to read the outcome. "
    "tabs / tab index=N / close_tab; back, forward, reload; wait text=... or ms=...; js "
    "code=... returns a value; console shows page errors; dialog accept=true|false "
    "answers confirm/prompt. Logins, CAPTCHAs and payments: action=show opens a window "
    "for the user to do it, hide goes back to the background. Refs change when the page "
    "reloads: use the latest."
)
PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": list(ACTIONS)},
        "url": {"type": "string", "description": "open: URL or workspace .html path"},
        "new_tab": {"type": "boolean", "description": "open: in a new tab"},
        "ref": {
            "type": "string",
            "description": "element ref from the page text, e.g. e12, or a CSS selector",
        },
        "text": {
            "type": "string",
            "description": "type: text (without ref: key presses for whatever has the "
            "focus); select: option; wait: text to wait for; dialog: prompt answer",
        },
        "submit": {"type": "boolean", "description": "type: press Enter after"},
        "append": {"type": "boolean", "description": "type: keep the field's text"},
        "key": {
            "type": "string",
            "description": "press: Enter, Tab, Escape, ArrowDown, Control+A, ...",
        },
        "x": {"type": "number", "description": "click/hover/scroll: x in screenshot pixels"},
        "y": {"type": "number", "description": "click/hover/scroll: y in screenshot pixels"},
        "to_ref": {"type": "string", "description": "drag: ref or CSS selector to drop on"},
        "place": {
            "type": "string",
            "enum": ["middle", "top", "bottom", "left", "right"],
            "description": "drag: where on to_ref, near that edge (default middle)",
        },
        "to_x": {"type": "number", "description": "drag: x to drop at, screenshot pixels"},
        "to_y": {"type": "number", "description": "drag: y to drop at, screenshot pixels"},
        "steps": {
            "type": "array",
            "items": {"type": "object"},
            "description": "steps: the actions in order, each with its own arguments; it "
            "stops at the first that fails",
        },
        "count": {"type": "integer", "description": "click: 2 for a double click"},
        "button": {"type": "string", "enum": ["left", "right", "middle"]},
        "direction": {"type": "string", "enum": ["down", "up", "left", "right"]},
        "amount": {"type": "integer", "description": "scroll: pixels (default most of a screen)"},
        "find": {"type": "string", "description": "snapshot: only lines containing this"},
        "full": {
            "type": "boolean",
            "description": "snapshot: the whole page; screenshot: full page",
        },
        "index": {"type": "integer", "description": "tab / close_tab: tab number from tabs"},
        "code": {
            "type": "string",
            "description": "js: an expression or statements; the last value is returned, a "
            "promise is awaited (30 s), so one call can act, wait and return the outcome",
        },
        "accept": {"type": "boolean", "description": "dialog: accept (true) or dismiss"},
        "paths": {"type": "array", "items": {"type": "string"}, "description": "upload: files"},
        "ms": {"type": "integer", "description": "wait: milliseconds (max 30000)"},
    },
    "required": ["action"],
}


def meant(args: dict[str, Any]) -> dict[str, Any]:
    """``args`` with the names this tool uses, where another name has a plain meaning."""
    out = {k: v for k, v in args.items() if k not in _MEANT_ARGS}
    for name, value in args.items():
        if name in _MEANT_ARGS:
            out.setdefault(_MEANT_ARGS[name], value)
    if (action := args.get("action")) in _MEANT_ACTIONS:
        out["action"] = _MEANT_ACTIONS[action]
    return out
