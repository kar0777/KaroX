"""The chat's /commands: names, arguments, help and the order they are suggested in."""

from __future__ import annotations

import re
from dataclasses import dataclass

from karox6.tui_text import Palette

APPROVAL_MODES = ("ask", "allow", "deny")

# These need the session: it is started for them.
SESSION_COMMANDS = frozenset(
    (
        "/diff",
        "/status",
        "/cost",
        "/compact",
        "/new",
        "/sessions",
        "/resume",
        "/key",
        "/model",
        "/models",
        "/provider",
        "/effort",
        "/fint",
        "/setup",
        "/bridge",
        "/undo",
        "/redo",
        "/fork",
        "/mcp",
        "/paste",
        "/export",
    )
)

# These only look or set something for the next request: the full screen answers them at
# once while a turn runs. The others change the session or the files and wait for its end.
LIVE_COMMANDS = frozenset(
    (
        "/help",
        "/status",
        "/cost",
        "/diff",
        "/effort",
        "/reasoning",
        "/approve",
        "/skills",
        "/sessions",
        "/mcp",
        "/copy",
    )
)


@dataclass(frozen=True, slots=True)
class CommandSpec:
    name: str
    usage: str
    summary: str
    group: str


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec("/new", "/new", "start a fresh session", "Session"),
    CommandSpec("/clear", "/clear", "clear the screen (keeps current session)", "Session"),
    CommandSpec("/sessions", "/sessions", "list recent sessions for this workspace", "Session"),
    CommandSpec("/resume", "/resume [ID|last]", "continue a saved session", "Session"),
    CommandSpec(
        "/fork", "/fork", "branch off: a copy of this conversation to try another way", "Session"
    ),
    CommandSpec(
        "/undo", "/undo", "take back the last turn: its file changes and messages", "Session"
    ),
    CommandSpec("/redo", "/redo", "put back the turn that /undo took away", "Session"),
    CommandSpec("/quit", "/quit", "leave the chat (/exit, /q, Ctrl+D)", "Session"),
    CommandSpec(
        "/diff",
        "/diff",
        "coloured workspace changes (git diff and untracked)",
        "Workspace & Context",
    ),
    CommandSpec(
        "/status", "/status", "session, model, tokens, context fill and cost", "Workspace & Context"
    ),
    CommandSpec(
        "/cost", "/cost", "detailed token breakdown and session cost", "Workspace & Context"
    ),
    CommandSpec(
        "/compact",
        "/compact [KEEP]",
        "compact conversation history to free context; add what it must keep",
        "Workspace & Context",
    ),
    CommandSpec(
        "/skills",
        "/skills [TEXT]",
        "skills and your slash commands; /NAME [ARGS] uses one",
        "Workspace & Context",
    ),
    CommandSpec(
        "/init",
        "/init [FOCUS]",
        "write AGENTS.md: this project's commands, layout and conventions",
        "Workspace & Context",
    ),
    CommandSpec(
        "/paste",
        "/paste",
        "attach the picture in the clipboard to your next message (Alt+V, Ctrl+V)",
        "Workspace & Context",
    ),
    CommandSpec(
        "/copy",
        "/copy [N|code]",
        "copy the last answer to the clipboard (N-th back, or its last code block)",
        "Workspace & Context",
    ),
    CommandSpec(
        "/export",
        "/export [FILE]",
        "save the conversation as Markdown (default: karox-<session>.md here)",
        "Workspace & Context",
    ),
    CommandSpec(
        "/model",
        "/model [NAME|NUMBER]",
        "the model and the provider's list; switch to another",
        "Model & Setup",
    ),
    CommandSpec("/models", "/models [TEXT]", "the models this provider offers", "Model & Setup"),
    CommandSpec(
        "/provider",
        "/provider [NAME]",
        "list the saved providers or switch to one",
        "Model & Setup",
    ),
    CommandSpec(
        "/reasoning", "/reasoning [show|hide]", "show or hide model reasoning", "Model & Setup"
    ),
    CommandSpec(
        "/effort",
        "/effort [LEVEL|off]",
        "show or change how hard the model reasons",
        "Model & Setup",
    ),
    CommandSpec(
        "/fint",
        "/fint [NAME|MODEL|off]",
        "a second, stronger model reads each finished change",
        "Model & Setup",
    ),
    CommandSpec("/key", "/key", "paste the API key (hidden; saved encrypted)", "Model & Setup"),
    CommandSpec("/setup", "/setup", "choose provider, model and key again", "Model & Setup"),
    CommandSpec(
        "/approve",
        "/approve ask|allow|deny",
        "dangerous commands: ask, allow, or deny",
        "Tools & Bridge",
    ),
    CommandSpec(
        "/bridge",
        "/bridge [agent|url|log|stop]",
        "connect ChatGPT/Claude via Tailscale Funnel MCP bridge",
        "Tools & Bridge",
    ),
    CommandSpec(
        "/mcp",
        "/mcp [SERVER | login SERVER | logout SERVER]",
        "MCP servers: state, tools, how to add one, signing in",
        "Tools & Bridge",
    ),
    CommandSpec(
        "/update",
        "/update [check|force]",
        "install the newest KaroX (restart to use it)",
        "Model & Setup",
    ),
    CommandSpec("/help", "/help", "show commands and keyboard shortcuts", "Tools & Bridge"),
)

COMMAND_ALIASES: dict[str, str] = {
    "/exit": "leave the chat (same as /quit)",
    "/q": "leave the chat (same as /quit)",
}

# a skill or command file named like a built-in command is never reachable as /NAME
BUILT_IN_NAMES = frozenset([c.name for c in COMMANDS] + list(COMMAND_ALIASES))

# What can follow a command, for its completion: (value, meaning).
ARGUMENTS: dict[str, tuple[tuple[str, str], ...]] = {
    "/approve": (
        ("ask", "ask before running dangerous commands"),
        ("allow", "run dangerous commands without asking"),
        ("deny", "refuse dangerous commands automatically"),
    ),
    "/bridge": (
        ("direct", "let the client model use KaroX tools"),
        ("agent", "hand tasks to KaroX's own model"),
        ("url", "show the secret no-auth connector link"),
        ("log", "show recent bridge requests"),
        ("stop", "stop the bridge and remove its Tailscale route"),
    ),
    "/update": (
        ("check", "only say whether a newer version is there"),
        ("force", "build and install even when up to date"),
    ),
    "/effort": (
        ("none", "thinking off where supported; otherwise the lowest level or provider default"),
        ("minimal", "the least reasoning, where the model has it"),
        ("low", "quick answers, little reasoning"),
        ("medium", "balanced"),
        ("high", "think harder (slower, more tokens)"),
        ("xhigh", "harder still, where the model has it"),
        ("max", "the most the model offers"),
        ("off", "the provider's default"),
    ),
    "/fint": (("off", "no second model"),),
    "/reasoning": (
        ("show", "display model reasoning as it streams"),
        ("hide", "hide model reasoning output"),
    ),
    "/copy": (("code", "the last code block of the answer"),),
    "/resume": (("last", "most recent saved session"),),
}

_HELP_GROUPS = ("Session", "Workspace & Context", "Model & Setup", "Tools & Bridge")

_HELP_SHORTCUTS: tuple[tuple[str, str], ...] = (
    ("@path", "mention a workspace file to attach it to your message"),
    ("@shot.png / Ctrl+V", "attach a picture: its path, or the one in the clipboard (Alt+V)"),
    ("mouse drag", "select conversation text; letting go copies it (see /copy)"),
    ("Enter / Alt+Enter", "send message / insert newline (Ctrl+J or trailing \\ also work)"),
    ("Tab", "complete /commands, arguments and @file paths"),
    ("Ctrl+R", "search persistent input history"),
    ("PgUp / PgDn / End", "scroll conversation (mouse wheel too; End / Ctrl+End jumps to bottom)"),
    ("Esc or Ctrl+C", "stop the running turn"),
    ("Ctrl+D", "exit chat at an empty prompt"),
)


def format_help(paint: Palette, mode: str) -> str:
    width = max(len(c.usage) for c in COMMANDS) + 2
    sections: list[str] = []
    for group in _HELP_GROUPS:
        rows = [paint("bold", group)]
        for cmd in COMMANDS:
            if cmd.group != group:
                continue
            note = f"{cmd.summary} (now: {mode})" if cmd.name == "/approve" else cmd.summary
            rows.append(f"  {paint('cyan', f'{cmd.usage:<{width}}')}{note}")
        sections.append("\n".join(rows))
    shortcuts = [paint("bold", "Input & Shortcuts")]
    for key, desc in _HELP_SHORTCUTS:
        shortcuts.append(f"  {paint('cyan', f'{key:<{width}}')}{desc}")
    sections.append("\n".join(shortcuts))
    return "\n\n".join(sections)


def rank_commands(prefix: str) -> list[CommandSpec]:
    """Commands for what is typed after "/": names that start with it, then names that
    hold it, then those whose description has a word starting with it."""
    needle = prefix.removeprefix("/")
    if not needle:
        return list(COMMANDS)
    starts = [c for c in COMMANDS if c.name.startswith(prefix)]
    inside = [c for c in COMMANDS if c not in starts and needle in c.name]
    described = [
        c
        for c in COMMANDS
        if c not in starts
        and c not in inside
        and len(needle) >= 3
        and any(word.startswith(needle) for word in re.findall(r"\w+", c.summary.lower()))
    ]
    return starts + inside + described
