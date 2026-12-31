"""``karox chat``: from the options to the first frame."""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from karox6 import cli_session, update_version
from karox6.cli_interrupts import _Interrupts, run_async

if TYPE_CHECKING:
    pass


def _chat(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    # No model yet: the chat starts with its setup (provider, model, key) instead.
    if not args.model and not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("--model is required (or set KAROX_MODEL, or run `karox` in a terminal)")
    interrupts = _Interrupts()  # before the frame: Ctrl+C must not raise inside the imports
    from karox6 import chat_exit
    from karox6.settings import default_home

    chat_exit.install(default_home())  # mouse modes off and a note on any exit
    splash = None
    try:
        try:
            # on screen before asyncio and prompt_toolkit are imported
            splash = _first_frame(args)
            return run_async(_start_chat(args, splash), interrupts)
        except KeyboardInterrupt:
            return 0
        except (ValueError, FileNotFoundError) as exc:
            if splash is not None:
                splash.close()
            sys.stderr.write(f"karox: {exc}\n")
            return 2
        except BaseException as exc:
            chat_exit.note_error(exc)
            raise
        finally:
            if splash is not None:
                splash.close()
    finally:
        interrupts.restore()


async def _start_chat(args: argparse.Namespace, splash: Any) -> int:
    # Imported here, where SIGTERM is already handled: it must not leave the first frame
    # on the terminal.
    from karox6.chat_start import run_chat

    return await run_chat(args, splash)


def _initial_window(args: argparse.Namespace) -> int:
    """The context budget shown before the session exists (as SessionConfig derives it)."""
    known = [v for v in (args.context_window, args.context_limit) if v]
    return min(known) if known else 400_000


def _first_frame(args: argparse.Namespace) -> Any:
    """Paint the full-screen chat's first frame right away (see karox6.splash); None when
    the chat will not start with that frame."""
    if not args.model or args.no_color or getattr(args, "inline", False):
        return None
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return None
    workspace = (args.cwd or Path.cwd()).expanduser().resolve()
    if not workspace.is_dir():
        return None
    from karox6 import __version__, splash
    from karox6.effort import default_effort, resolve_effort

    theme, legacy = _look(args, True)
    provider_name = args.provider or cli_session.default_provider(args.model, args.base_url)
    effort, _note = resolve_effort(
        args.reasoning_effort,
        provider_name,
        args.model or "",
        getattr(args, "model_efforts", {}) or {},
        args.base_url,
    )
    return splash.show(
        version=__version__,
        model=args.model,
        provider=args.provider,
        workspace=workspace,
        approval_mode=args.approve_dangerous,
        context_window=_initial_window(args),
        effort=effort or "",
        effort_default=default_effort(args.model or "", args.base_url),
        theme=theme,
        legacy_glyphs=legacy,
    )


def _look(args: argparse.Namespace, color: bool) -> tuple[Any, bool]:
    """The chat's theme (karox6.tui_theme) for this terminal, and whether its glyphs must
    stay within what a classic Windows console font draws."""
    from karox6.tui_text import legacy_console
    from karox6.tui_theme import Theme, color_depth, theme_name

    depth = color_depth() if color else 0
    return Theme(theme_name(getattr(args, "theme", None)), depth), legacy_console()


def _start_update_check(args: argparse.Namespace, home: Path, app: Any) -> None:
    """Look for a newer KaroX in the background (at most once a day; see karox6.update):
    a daemon thread, so neither the first frame nor the exit waits for the network. Off
    with ``update_check = false`` or KAROX_UPDATE_CHECK=0, and when KaroX runs from a
    source tree; KAROX_UPDATE_CHECK=1 forces it on either way."""
    import asyncio
    import threading

    from karox6 import update

    # /update installs from this source even when the background check below is off.
    settings = {k: getattr(args, k, None) for k in ("update_repo", "update_branch")}
    source = update.Source.from_settings(settings)
    app.updates.source = source

    wanted = os.environ.get("KAROX_UPDATE_CHECK", "")
    if wanted == "0" or (
        wanted != "1"
        and (getattr(args, "update_check", True) is False or update_version.from_checkout())
    ):
        return
    loop = asyncio.get_running_loop()

    def check() -> None:
        with contextlib.suppress(Exception):
            found = update.check_cached(home, source)
            if found:
                loop.call_soon_threadsafe(app.updates.notice, found)

    threading.Thread(target=check, name="karox-update-check", daemon=True).start()


def _start_catalog_refresh(args: argparse.Namespace, home: Path, app: Any) -> None:
    """Download the open model catalog (which models take pictures, their windows; see
    karox6.model_catalog) at most once a day, in a daemon thread; the session looks its
    model up again when a new digest arrived. Off with ``model_catalog = false`` or
    KAROX_MODEL_CATALOG=0."""
    import asyncio
    import threading

    from karox6 import model_catalog

    wanted = os.environ.get("KAROX_MODEL_CATALOG", "")
    if wanted == "0" or (wanted != "1" and getattr(args, "model_catalog", True) is False):
        return
    if not model_catalog.due(home):
        return
    loop = asyncio.get_running_loop()

    def reread() -> None:
        session = getattr(app, "session", None)
        if session is not None:
            session.reread_model_facts()

    def fetch() -> None:
        with contextlib.suppress(Exception):
            if model_catalog.refresh(home):
                loop.call_soon_threadsafe(reread)

    threading.Thread(target=fetch, name="karox-model-catalog", daemon=True).start()
