"""`karox` command line entry point.

Imports stay inside the functions: `karox --version` must not pay for the agent
stack (startup budget 300 ms, checked in CI by scripts/perf_check.py).
"""

from __future__ import annotations

import argparse
import contextlib
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from karox6 import cli_output, cli_session
from karox6.cli_args import build_parser
from karox6.cli_chat import chat
from karox6.cli_interrupts import run_async
from karox6.cli_mcp import mcp

EXIT_CODES = {"completed": 0, "error": 1, "limit": 3, "loop": 4, "cancelled": 130}


def safe_streams() -> None:
    """Piped output is UTF-8 (JSON Lines are UTF-8 by definition; on Windows a redirected
    stream would otherwise use the ANSI code page, e.g. cp1251), and no stream ever raises
    on a character its encoding lacks: one emoji from the model used to end a run."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            if stream.isatty():
                reconfigure(errors="replace")
            else:
                reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def read_piped_text() -> str:
    """A task piped on stdin: UTF-8 (BOM allowed) as other tools write it, else the
    locale's code page. sys.stdin alone would decode UTF-8 as cp1251 on Windows."""
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is None:
        return sys.stdin.read()
    data: bytes = buffer.read()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        import locale

        return data.decode(locale.getpreferredencoding(False), errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    from karox6.settings import SettingsError, load_settings, requested_profile

    safe_streams()
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        settings = load_settings(requested_profile(argv))
    except SettingsError as exc:
        # A broken config.toml must not lock the user out of the ways out of it.
        if not (
            set(argv) & {"--version", "-h", "--help"} or argv[:1] in (["uninstall"], ["update"])
        ):
            sys.stderr.write(
                f"karox: {exc}\n"
                "(fix that file, or remove it; `karox uninstall` removes everything)\n"
            )
            return 2
        sys.stderr.write(f"karox: {exc}; going on without the config file\n")
        settings = {}
    if argv[:1] == ["local"] and not set(argv) & {"-h", "--help"}:
        try:
            chosen = _local(argv, settings)
        except KeyboardInterrupt:  # at a question, a download or a server that still loads
            sys.stderr.write("\n")
            return EXIT_CODES["cancelled"]
        if chosen is None:
            return 1
        argv, settings = chosen
    parser = build_parser(settings)
    if not argv and sys.stdin.isatty() and sys.stdout.isatty():
        argv = ["chat"]
    args = parser.parse_args(argv)
    if hasattr(args, "provider") and not args.provider:
        args.provider = cli_session.default_provider(args.model, args.base_url)
    return _start(args, parser, argv, settings)


def _start(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    argv: list[str],
    settings: dict[str, Any],
) -> int:
    if args.command == "run":
        return _run(args, parser)
    if args.command == "chat":
        return chat(args, parser)
    if args.command == "mcp":
        return mcp(args, parser, argv)
    if args.command == "update":
        return _update(args, settings)
    if args.command == "uninstall":
        return _uninstall(args)
    if args.command == "plugin":
        return _plugin(args)
    if args.command == "skills":
        return _skills_list()
    if args.command == "debug" and args.debug_command == "rss":
        return _debug_rss()
    parser.print_help()
    return 0


def _local(argv: list[str], settings: dict[str, Any]) -> tuple[list[str], dict[str, Any]] | None:
    """``karox local [MODEL] [run TASK...]`` as the command it stands for: the settings with
    the model of this computer in place of the usual one (and of its key)."""
    from karox6.credentials import env_key
    from karox6.local_models import choose
    from karox6.settings import PROVIDER_KEYS, save_provider, saved_providers

    rest = argv[1:]
    wanted = rest.pop(0) if rest and rest[0] not in ("run", "chat") and rest[0][:1] != "-" else None

    if wanted is None:  # named the way the other commands take it
        named = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
        named.add_argument("-m", "--model")
        wanted = named.parse_known_args(rest)[0].model

    def write(text: str) -> None:
        sys.stderr.write(text)
        sys.stderr.flush()

    def ask(question: str) -> str:
        if not sys.stdin.isatty():
            return "n"  # nobody is there to choose or to agree to a download
        write(question)
        return sys.stdin.readline() or "n"

    chosen = choose(wanted, ask, write)
    if chosen is None:
        return None
    server, model = chosen
    values = {"provider": "openai-chat", "base_url": server.base_url, "model": model}
    # Its own key name, which holds none: the unnamed key belongs to another server.
    values["saved_key"] = f"local-{server.key}"
    if not any(a.startswith("--api-key-env") for a in rest):
        for name in ("KAROX_API_KEY", str(settings.get("api_key_env") or "")):
            env_key(name)  # not for this server, nor for the agent's commands
        settings = {**settings, "api_key_env": ""}
    if not saved_providers() and not settings.get("model"):  # the first start: `karox` from now on
        save_provider(server.key, values)
    theirs = {*PROVIDER_KEYS, "context_window", "max_cost", "fint"} - {"api_key_env"}
    kept = {k: v for k, v in settings.items() if k not in theirs and k[:6] != "price_"}
    return (rest if rest[:1] in (["run"], ["chat"]) else ["chat", *rest]), {**kept, **values}


def _plugin(args: argparse.Namespace) -> int:
    from karox6 import plugins
    from karox6.settings import default_home

    home = default_home()
    verb = args.plugin_command
    try:
        if verb == "list":
            found = plugins.plugins(home)
            if not found:
                print(f"No plugins in {plugins.root(home)} (karox plugin install SOURCE).")
            for p in found:
                state = "" if p.enabled else " (disabled)"
                what = ", ".join(p.parts()) or "nothing usable"
                version = f" {p.version}" if p.version else ""
                print(f"{p.name}{version}{state}: {what}")
                if p.description:
                    print(f"    {p.description}")
            return 0
        if verb == "install":
            p = plugins.install(home, args.source, name=args.name)
            print(f"Installed {p.name}: {', '.join(p.parts())} ({p.folder}).")
            print("New chats use it; a chat already open picks it up after a restart.")
            return 0
        if verb == "remove":
            p = plugins.remove(home, args.name)
            print(f"Removed {p.name}.")
            return 0
        p = plugins.set_enabled(home, args.name, verb == "enable")
        print(f"{p.name} is {'enabled' if p.enabled else 'disabled'}.")
        return 0
    except (plugins.PluginError, OSError, ValueError) as exc:
        sys.stderr.write(f"karox: {exc}\n")
        return 1


def _skills_list() -> int:
    from karox6.core.prompt import find_git_root
    from karox6.settings import default_home
    from karox6.skills import discover

    workspace = Path.cwd()
    found = discover(workspace, default_home(), git_root=find_git_root(workspace), commands=True)
    if not found:
        print("No skills or slash commands found (see `karox --help` and docs/guide.md).")
    for s in found:
        mark = "/" if s.kind == "command" else ""
        print(f"{mark}{s.name} [{s.source}] {s.description[:100]}")
    return 0


def _uninstall(args: argparse.Namespace) -> int:
    from karox6 import uninstall

    try:
        uninstall.launch(yes=args.yes, keep_data=args.keep_data)
    except (uninstall.UninstallError, OSError) as exc:
        sys.stderr.write(f"karox: uninstall failed: {exc}\n")
        return 1
    sys.stdout.write(
        "The uninstaller opened in a new window: it lists what it removes and asks once.\n"
    )
    return 0


def _update(args: argparse.Namespace, settings: dict[str, Any]) -> int:
    from karox6 import update, update_process
    from karox6.tui_text import plain_text

    source = update.Source.from_settings(settings, args.repo, args.branch)

    def out(line: str) -> None:
        # progress/subject lines carry bytes the remote repo wrote — never raw to a tty
        sys.stdout.write(plain_text(line) + "\n")
        sys.stdout.flush()

    try:
        result = update.run_update(source, out, force=args.force, check_only=args.check)
    except update_process.UpdateError as exc:
        sys.stderr.write(f"karox: update failed: {plain_text(str(exc))}\n")
        return 1
    for line in update.describe(result):
        out(line)
    if result.status == "available" and args.check:
        out("run `karox update` to install it")
    return 0


def _debug_rss() -> int:
    """Import everything a headless run imports, then report RSS."""
    import karox6.stack  # noqa: F401  (side effect: imports the headless stack)
    from karox6.sysinfo import rss_mb

    sys.stdout.write(f"{rss_mb():.1f}\n")
    return 0


def _run(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:

    task = " ".join(args.task).strip()
    if task in ("", "-"):
        if sys.stdin.isatty() and task == "":
            parser.error("give a task, or pipe it on stdin")
        task = read_piped_text().strip()
    if not task:
        parser.error("empty task")
    if not args.model:
        parser.error("--model is required (or set KAROX_MODEL)")
    try:
        return run_async(_run_async(args, task))
    except KeyboardInterrupt:
        return EXIT_CODES["cancelled"]
    except (ValueError, FileNotFoundError) as exc:
        sys.stderr.write(f"karox: {exc}\n")
        return 2


def _second(args: argparse.Namespace, config: Any, provider: Any) -> Any:
    """The model of --fint. Before any MCP server starts: its key leaves the environment."""
    if not args.fint:
        return None
    from karox6.second_model import second_model, unknown_name

    second = second_model(args.fint, config, provider)
    if note := unknown_name(args.fint, second, provider):
        sys.stderr.write(f"karox: {note}\n")
    if second is not None and config.max_cost_usd and second.price is None:
        sys.stderr.write("karox: --max-cost does not count the review: its price is unknown\n")
    return second


async def _run_async(args: argparse.Namespace, task: str) -> int:
    from karox6.core.session import Session
    from karox6.core.store import resume_kwargs
    from karox6.settings import default_home

    home = (args.home or default_home()).expanduser().resolve()
    workspace = (args.cwd or Path.cwd()).expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError(f"workspace {workspace} is not a directory")
    config = cli_session.session_config(
        args, workspace, home, stream_deltas=args.stream or not args.json
    )
    # The key leaves the environment before any MCP server starts: they inherit it.
    provider = cli_session.provider(args)
    mcp_handles: list[Any] = []
    second = None
    status = "error"
    try:
        second = _second(args, config, provider)
        mcp_tools, mcp_handles = await cli_session.mcp_tools(args, home)
        approver = cli_output.approver(args.approve_dangerous, json_mode=args.json)
        session_kwargs = (
            resume_kwargs(home, args.resume, workspace=workspace) if args.resume else {}
        )
        session = Session(
            config, provider, approver=approver, extra_tools=mcp_tools, **session_kwargs
        )
        session.review.by = second
        render = cli_output.JsonRenderer() if args.json else cli_output.TextRenderer()
        async with contextlib.aclosing(session.run(task)) as events:
            async for event in events:
                render(event)
                if event.type == "run_finished":
                    status = getattr(event, "status", "error")
    finally:
        if second is not None and second.provider is not None:
            await second.provider.aclose()
        await provider.aclose()
        await cli_session.close_mcp(mcp_handles)
    return EXIT_CODES.get(status, 1)
