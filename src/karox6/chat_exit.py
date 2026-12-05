"""How a chat ends: leave the terminal usable and leave a note saying why.

The full-screen chat turns on mouse reporting. If the process ends without prompt_toolkit's
cleanup (an unhandled error in a thread, os._exit, a fatal native error), the terminal keeps
reporting every mouse move to the shell as text such as ``[555;98;30M``. ``install`` adds an
exit hook that switches those modes off again and records each exit, with any unhandled
error and a native-crash traceback (faulthandler), in ``<KAROX_HOME>/logs/chat-exit.log``.
A process killed outright (TerminateProcess, a closed window) runs no hook: then the log has
a start line without a matching exit line, which itself tells that story.
"""

from __future__ import annotations

import atexit
import faulthandler
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import IO, Any

# mouse tracking (X10, button, any-motion, SGR, urxvt), bracketed paste off; cursor shown
RESET_TERMINAL = "\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1015l\x1b[?2004l\x1b[?25h"
MAX_LOG_BYTES = 256_000

_state: dict[str, Any] = {}


def install(home: Path, stream: IO[str] | None = None) -> Path | None:
    """Call once before the chat's first frame. Returns the log path (None if unwritable)."""
    if _state:
        return _state.get("path")
    out = stream if stream is not None else sys.stdout
    path: Path | None = home / "logs" / "chat-exit.log"
    log: IO[str] | None = None
    try:
        assert path is not None
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > MAX_LOG_BYTES:
            path.replace(path.with_suffix(".log.1"))
        log = path.open("a", encoding="utf-8", buffering=1)
        log.write(f"{_now()} start pid={os.getpid()} cwd={os.getcwd()}\n")
        faulthandler.enable(file=log, all_threads=True)
    except OSError:
        path, log = None, None
    _state.update(path=path, log=log, out=out)

    def thread_hook(hook: threading.ExceptHookArgs) -> None:
        name = getattr(hook.thread, "name", "?")
        _note(
            f"unhandled error in thread {name}", hook.exc_type, hook.exc_value, hook.exc_traceback
        )
        previous_thread_hook(hook)

    previous_thread_hook = threading.excepthook
    threading.excepthook = thread_hook
    atexit.register(_on_exit)
    return path


def note_error(exc: BaseException) -> None:
    """Record an error that is about to end the chat."""
    _note("chat ended by an error", type(exc), exc, exc.__traceback__)


def _note(what: str, exc_type: Any, exc: Any, tb: Any) -> None:
    log = _state.get("log")
    if log is None:
        return
    try:
        log.write(f"{_now()} {what}:\n")
        log.write("".join(traceback.format_exception(exc_type, exc, tb)))
    except (OSError, ValueError):
        pass


def _on_exit() -> None:
    out = _state.get("out")
    try:
        if out is not None and out.isatty():
            out.write(RESET_TERMINAL)
            out.flush()
    except (OSError, ValueError, AttributeError):  # closed or replaced stdout
        pass
    log = _state.get("log")
    if log is not None:
        try:
            log.write(f"{_now()} exit pid={os.getpid()}\n")
            faulthandler.disable()
            log.close()
        except (OSError, ValueError):
            pass


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")
