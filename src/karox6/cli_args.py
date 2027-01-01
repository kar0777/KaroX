"""The command line: every command and its options."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any


def build_parser(settings: dict[str, Any] | None = None) -> argparse.ArgumentParser:
    from karox6 import __version__

    parser = argparse.ArgumentParser(prog="karox", description="KaroX 6 coding agent")
    parser.add_argument("--version", action="version", version=f"karox {__version__}")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="run one task headless (text or JSON-lines output)")
    run.add_argument("task", nargs="*", help="task text; '-' or nothing reads stdin")
    _add_session_args(run, settings)
    run.add_argument("--cwd", type=Path, default=None, help="workspace directory")
    run.add_argument("--json", action="store_true", help="JSON-lines event stream on stdout")
    run.add_argument("--stream", action="store_true", help="include text/reasoning deltas")
    run.add_argument("--resume", default=None, help="session id or 'last'")
    run.add_argument(
        "--approve-dangerous",
        choices=["ask", "deny", "allow"],
        default=None,
        help="destructive commands: ask (TTY default), deny (non-interactive default), allow",
    )

    chat = sub.add_parser("chat", help="interactive chat in the terminal (default on a TTY)")
    _add_session_args(chat, settings)
    chat.add_argument("--cwd", type=Path, default=None, help="workspace directory")
    chat.add_argument("--resume", default=None, help="session id or 'last'")
    chat.add_argument(
        "-c",
        "--continue",
        dest="resume",
        action="store_const",
        const="last",
        help="continue this project's last session (same as --resume last)",
    )
    chat.add_argument(
        "--fork",
        default=None,
        metavar="ID|last",
        help="start a new session as a copy of a saved one (the original stays as it is)",
    )
    chat.add_argument(
        "--no-undo",
        action="store_true",
        help="do not record the workspace around each turn (/undo then restores no files)",
    )
    chat.add_argument(
        "--approve-dangerous",
        choices=["ask", "deny", "allow"],
        default="ask",
        help="destructive commands: ask (default), deny, allow",
    )
    chat.add_argument("--no-color", action="store_true", help="plain output without ANSI colors")
    chat.add_argument(
        "--theme",
        choices=["auto", "mid", "dark", "light", "ansi"],
        default=argparse.SUPPRESS,  # not None: that would shadow config.toml's `theme`
        help="colours: auto (default), dark, light, mid (any background), ansi (16 colours)",
    )
    chat.add_argument(
        "--inline",
        action="store_true",
        help="run in inline scrollback mode instead of the full-screen TUI",
    )

    for p in (run, chat):
        p.add_argument(
            "--fint",
            metavar="WHO",
            help="a second, stronger model reads the finished change once, the first one repairs "
            "what it finds: a saved provider, PROVIDER/MODEL, or a model of the same provider",
        )

    local = sub.add_parser(
        "local",
        help="chat with a model on this computer (Ollama, LM Studio, ...): no key, no account",
        description="Finds the model server on this computer; with Ollama it offers to download "
        "a model that fits. `karox local run TASK` works without the chat.",
    )
    local.add_argument("model", nargs="?", help="a model of that server, such as qwen3.5:4b")
    mcp = sub.add_parser(
        "mcp", help="serve KaroX to MCP clients (stdio, or Streamable HTTP with --http)"
    )
    _add_session_args(mcp, settings)
    mcp.add_argument(
        "--http",
        default=None,
        metavar="[HOST:]PORT",
        help="serve Streamable HTTP instead of stdio (host defaults to 127.0.0.1)",
    )
    mcp.add_argument(
        "--direct",
        action="store_true",
        help="serve KaroX's file and shell tools to the client's own model (no --model, no "
        "second model; read, write, edit, grep, glob, the shell and background jobs)",
    )
    mcp.add_argument(
        "--no-screenshot",
        action="store_true",
        help="with --direct: leave out the screenshot tool (the client cannot see the screen)",
    )
    mcp.add_argument(
        "--no-browser",
        action="store_true",
        help="with --direct: leave out the browser tool (the client cannot use a web browser "
        "on this machine)",
    )
    mcp.add_argument(
        "--no-desktop",
        action="store_true",
        help="with --direct: leave out the desktop tool (the client cannot use apps on this "
        "Windows desktop)",
    )
    mcp.add_argument(
        "--root",
        type=Path,
        default=None,
        help="project root: runs (or --direct tools) work here or below (default: current "
        "directory)",
    )
    mcp.add_argument("--any-cwd", action="store_true", help="let clients run in any directory")
    mcp.add_argument(
        "--token-env",
        default="KAROX_MCP_TOKEN",
        help="environment variable with the HTTP access token (if unset: a random token "
        "kept in <home>/mcp/http-token, so the connector URL survives restarts)",
    )
    mcp.add_argument(
        "--new-token",
        action="store_true",
        help="replace the kept HTTP access token (the old connector URL stops working)",
    )
    mcp.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="extra browser origin allowed to call the HTTP endpoint",
    )
    mcp.add_argument(
        "--approve-dangerous",
        choices=["ask", "deny", "allow"],
        default="ask",
        help="destructive commands: ask the client (karox_approve; with --direct the call is "
        "refused until repeated with confirmed: true), deny, or allow",
    )
    mcp.add_argument("--approval-timeout", type=float, default=600.0, help="seconds, then deny")
    mcp.add_argument(
        "--no-redact",
        action="store_true",
        help="send tool output as it is (by default likely secrets are masked: keys, tokens, "
        "passwords, values of secret environment variables)",
    )
    mcp.add_argument(
        "--tunnel",
        choices=("tailscale", "tailnet"),
        default=None,
        help="with --http: an HTTPS address through Tailscale; 'tailscale' is public (Funnel: "
        "ChatGPT, Claude and other hosted connectors), 'tailnet' only your devices (Serve)",
    )
    mcp.add_argument(
        "--supervise",
        action="store_true",
        help="with --http: run the server as a child process and start it again when it "
        "exits unexpectedly (waits 1 s, doubling up to 60 s); Ctrl+C stops both",
    )

    update = sub.add_parser(
        "update", help="install the newest KaroX from its git branch into this environment"
    )
    update.add_argument(
        "--check", action="store_true", help="only say whether a newer version is there"
    )
    update.add_argument(
        "--force", action="store_true", help="build and install even when already up to date"
    )
    update.add_argument("--repo", default=None, help="git repository to update from")
    update.add_argument("--branch", default=None, help="branch of that repository")

    remove = sub.add_parser(
        "uninstall",
        help="remove KaroX from this computer: the program and its data (~/.karox6); "
        "lists everything and asks once",
    )
    remove.add_argument("--yes", action="store_true", help="do not ask")
    remove.add_argument(
        "--keep-data", action="store_true", help="keep settings, saved keys and sessions"
    )

    plugin = sub.add_parser(
        "plugin", help="install and manage plugins (skills, slash commands, MCP servers)"
    )
    plugin_sub = plugin.add_subparsers(dest="plugin_command", required=True)
    plugin_sub.add_parser("list", help="the installed plugins and what each brings")
    add = plugin_sub.add_parser("install", help="copy a plugin folder or clone a git repository")
    add.add_argument("source", help="a local folder or a git URL")
    add.add_argument("--name", default=None, help="the name to install it under")
    for verb, text in (
        ("remove", "delete an installed plugin"),
        ("enable", "turn a disabled plugin back on"),
        ("disable", "keep a plugin installed but unused"),
    ):
        plugin_sub.add_parser(verb, help=text).add_argument("name")
    sub.add_parser("skills", help="list the skills and slash commands KaroX finds here")

    debug = sub.add_parser("debug", help="diagnostics for developers")
    debug_sub = debug.add_subparsers(dest="debug_command", required=True)
    debug_sub.add_parser("rss", help="load the headless stack and print resident memory (MiB)")
    return parser


def _add_session_args(p: argparse.ArgumentParser, settings: dict[str, Any] | None) -> None:
    """Model, provider and session options shared by `run`, `chat` and `mcp`."""
    p.add_argument(
        "--profile",
        default=None,
        help="use [profiles.NAME] of the config file (<KAROX_HOME>/config.toml)",
    )
    p.add_argument("-m", "--model", default=os.environ.get("KAROX_MODEL"))
    p.add_argument(
        "--provider",
        default=os.environ.get("KAROX_PROVIDER"),
        help="openai-chat | openai-responses | anthropic | gemini (default: anthropic for "
        "claude-* models on Anthropic's API, else openai-chat)",
    )
    p.add_argument("--base-url", default=os.environ.get("KAROX_BASE_URL"))
    p.add_argument(
        "--api-key-env",
        default="KAROX_API_KEY",
        help="name of the environment variable holding the API key (never pass keys as args)",
    )
    p.add_argument("--home", type=Path, default=None, help="KaroX state dir (sessions)")
    p.add_argument(
        "--max-steps", type=int, default=None, help="model calls per turn (default: no limit)"
    )
    p.add_argument("--max-seconds", type=float, default=None)
    p.add_argument("--max-cost", type=float, default=None, help="USD, needs --price-*")
    p.add_argument(
        "--context-window",
        type=int,
        default=None,
        help="tokens the served model accepts (default: unknown, learned from a context error)",
    )
    p.add_argument(
        "--context-limit",
        type=int,
        default=400_000,
        help="working context budget in tokens; history is compacted near the smaller of this "
        "and --context-window (default: 400000)",
    )
    p.add_argument("--max-output-tokens", type=int, default=None)
    p.add_argument("--compact-at", type=int, default=None, help="tokens")
    p.add_argument(
        "--reasoning-effort",
        "--effort",
        dest="reasoning_effort",
        default=None,
        help="reasoning effort on the universal scale (off/default: the provider default)",
    )
    p.add_argument("--temperature", type=float, default=None)
    p.add_argument("--price-input", type=float, default=None, help="USD per 1M tokens")
    p.add_argument("--price-output", type=float, default=None)
    p.add_argument("--price-cached", type=float, default=None)
    p.add_argument("--apply-patch", action="store_true", help="offer the apply_patch tool")
    p.add_argument(
        "--no-snapshot",
        action="store_true",
        help="do not copy changed files to <session>/submissions at the end of the run",
    )
    p.add_argument("--replay-reasoning", choices=["all", "turn", "none"], default="all")
    p.add_argument("--system-prompt-file", type=Path, default=None)
    p.add_argument(
        "--append-system-prompt", default=None, help="text added after the built-in system prompt"
    )
    p.add_argument("--extra-body", default=None, help="JSON object merged into requests")
    p.add_argument("--no-sse", action="store_true", help="disable streaming HTTP responses")
    p.add_argument("--request-timeout", type=float, default=900.0)
    p.add_argument(
        "--mcp-config",
        type=Path,
        default=None,
        help="MCP servers to use as tools (JSON with 'mcpServers'; default <home>/mcp.json)",
    )
    p.add_argument("--no-mcp", action="store_true", help="do not load MCP servers")
    p.add_argument(
        "--subagents",
        action="store_true",
        help="offer the agent tool: delegate investigations to child sessions (experimental)",
    )
    p.add_argument(
        "--final-check",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="offer final_check where there is pytest: new tests on the change and on the "
        "original code plus the related tests in one call, instead of whole test suites by "
        "shell (default: on)",
    )
    p.add_argument(
        "--memory",
        action="store_true",
        help="tell the model with its first message about the project's last sessions "
        "(experimental)",
    )
    p.add_argument(
        "--progress-guard",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="inject a wrap-up notice after prolonged steps without progress (default: on)",
    )
    if settings:
        p.set_defaults(**settings)
