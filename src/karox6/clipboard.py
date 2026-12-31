"""The system clipboard, both ways, with no third-party library.

Pictures: read as a PNG file (``/paste``, Alt+V, Ctrl+V in the chat). Windows reads
through the Win32 clipboard API (the PNG a browser or the Snipping Tool puts there,
else the plain bitmap, converted here); macOS uses ``pngpaste`` or AppleScript; Linux
uses ``wl-paste`` (Wayland) or ``xclip`` (X11).

Text: ``grab_text`` reads it (Ctrl+V), ``copy_text`` writes it (mouse-drag copy,
``/copy``). Windows writes CF_UNICODETEXT through ctypes Win32 calls, macOS ``pbcopy``,
Linux ``wl-copy`` / ``xclip`` / ``xsel``; when none of these can work (an SSH session),
``copy_text`` falls back to an OSC 52 sequence for the caller to emit.

KAROX_FAKE_CLIPBOARD=<dir> replaces the real clipboard with files in <dir>
(``text`` holds text, ``image.png`` a picture): how the terminal tests exercise these
paths without touching the user's clipboard.
"""

from __future__ import annotations

import base64
import contextlib
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path, PurePath
from typing import Any

_FAKE_ENV = "KAROX_FAKE_CLIPBOARD"


class ClipboardError(Exception):
    pass


async def in_daemon_thread[T](fn: Callable[..., T], *args: Any) -> T:
    """``fn(*args)`` in a daemon thread, awaited. A clipboard call can block for as long
    as another program holds the clipboard, and ``asyncio.to_thread`` would make
    ``asyncio.run`` wait for that thread at exit; a daemon thread is simply left behind."""
    import asyncio
    import threading

    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def deliver(setter: Callable[[Any], None], value: Any) -> None:
        if not future.done():
            setter(value)

    def work() -> None:
        try:
            result = fn(*args)
        except BaseException as exc:
            outcome: tuple[Callable[[Any], None], Any] = (future.set_exception, exc)
        else:
            outcome = (future.set_result, result)
        with contextlib.suppress(RuntimeError):  # the loop is gone: nobody waits
            loop.call_soon_threadsafe(deliver, *outcome)

    threading.Thread(target=work, name="karox-clipboard", daemon=True).start()
    return await future


def _fake_dir() -> Path | None:
    raw = os.environ.get(_FAKE_ENV)
    return Path(raw) if raw else None


def grab_image(target: Path) -> Path:
    """Write the clipboard's picture to ``target`` (a .png path) and return it.
    Raises ClipboardError with a message for the user when there is none."""
    fake = _fake_dir()
    if fake is not None:
        source = fake / "image.png"
        data = source.read_bytes() if source.is_file() else None
    elif sys.platform == "win32":
        from karox6.clipboard_windows import _windows_png

        data = _windows_png()
    elif sys.platform == "darwin":
        data = _mac_png(target)
    else:
        data = _linux_png()
    if not data:
        raise ClipboardError("the clipboard holds no picture (copy an image or a screenshot first)")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


# -- text: read (Ctrl+V) --------------------------------------------------------------


def grab_text() -> str | None:
    """The clipboard's text; None when it holds none (an image-only clipboard, files,
    nothing). Raises ClipboardError only when no clipboard can be read at all."""
    fake = _fake_dir()
    if fake is not None:
        try:
            return (fake / "text").read_text(encoding="utf-8")
        except OSError:
            return None
    if sys.platform == "win32":
        from karox6.clipboard_windows import _windows_text_get

        return _windows_text_get()
    if sys.platform == "darwin":
        if not shutil.which("pbpaste"):
            raise ClipboardError("reading the clipboard needs pbpaste")
        data = _run(["pbpaste"])
        return data.decode("utf-8", errors="replace") if data else None
    found = False
    for command in (
        ["wl-paste", "--type", "text", "--no-newline"],
        ["xclip", "-selection", "clipboard", "-o"],
        ["xsel", "--clipboard", "--output"],
    ):
        if shutil.which(command[0]):
            found = True
            data = _run(command)
            if data:
                return data.decode("utf-8", errors="replace")
    if not found:
        raise ClipboardError("reading the clipboard needs wl-paste (Wayland) or xclip/xsel (X11)")
    return None


# -- text: write (drag copy, /copy) ---------------------------------------------------


def osc52(text: str) -> str:
    """The OSC 52 escape sequence that asks the terminal to put ``text`` on the
    clipboard (works over SSH; many terminals honour it)."""
    return "\x1b]52;c;" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "\x07"


def copy_text(text: str, *, emit_osc52: Callable[[str], None] | None = None) -> str:
    """Put ``text`` on the system clipboard and return how it got there
    (``"win32"``, ``"pbcopy"``, ``"wl-copy"``, ``"xclip"``, ``"xsel"`` or ``"osc52"``
    when no system mechanism worked and ``emit_osc52`` was called instead).
    Raises ClipboardError with a readable reason when nothing works."""
    fake = _fake_dir()
    if fake is not None:
        fake.mkdir(parents=True, exist_ok=True)
        (fake / "text").write_text(text, encoding="utf-8")
        return "fake"
    if sys.platform == "win32":
        from karox6.clipboard_windows import _windows_text_set

        _windows_text_set(text)
        return "win32"
    reasons: list[str] = []
    commands: list[tuple[str, list[str]]]
    if sys.platform == "darwin":
        commands = [("pbcopy", ["pbcopy"])]
    else:
        commands = [
            ("wl-copy", ["wl-copy"]),
            ("xclip", ["xclip", "-selection", "clipboard"]),
            ("xsel", ["xsel", "--clipboard", "--input"]),
        ]
    for name, command in commands:
        if not shutil.which(name):
            continue
        try:
            _pipe(command, text.encode("utf-8"))
        except ClipboardError as exc:
            reasons.append(str(exc))
            continue
        return name
    if emit_osc52 is not None:
        emit_osc52(osc52(text))
        return "osc52"
    tried = "pbcopy" if sys.platform == "darwin" else "wl-copy, xclip or xsel"
    detail = f" ({'; '.join(reasons)})" if reasons else ""
    raise ClipboardError(
        f"no clipboard tool found: install {tried} to copy{detail}; "
        "in an SSH session a terminal with OSC 52 works too"
    )


def _pipe(command: list[str], data: bytes) -> None:
    """Feed ``data`` to a clipboard tool. These tools fork a server that keeps the
    clipboard alive and may inherit our pipes, so nothing here waits for a pipe to
    close: wl-copy's output goes to the null device, the others' errors to a file."""
    import tempfile

    quiet = command[0] == "wl-copy"
    try:
        with tempfile.TemporaryFile() as errors:
            proc = subprocess.run(
                command,
                input=data,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL if quiet else errors,
                timeout=10,
                check=False,
            )
            errors.seek(0)
            detail = errors.read().decode("utf-8", errors="replace").strip().splitlines()
    except (OSError, subprocess.SubprocessError) as exc:
        raise ClipboardError(f"{command[0]} failed to start: {exc}") from exc
    if proc.returncode != 0:
        raise ClipboardError(f"{command[0]} failed: {detail[0] if detail else 'no details'}")


def _run(command: list[str]) -> bytes | None:
    try:
        proc = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 and proc.stdout else None


def _mac_png(target: Path) -> bytes | None:
    if shutil.which("pngpaste"):
        return _run(["pngpaste", "-"])
    target.parent.mkdir(parents=True, exist_ok=True)
    _run(["osascript", "-e", _mac_script(target)])
    try:
        data = target.read_bytes()
    except OSError:
        return None
    if not data:
        # The script creates the file before it knows whether there is a picture.
        with contextlib.suppress(OSError):
            target.unlink()
        return None
    return data


def _mac_script(target: PurePath) -> str:
    """AppleScript that writes the clipboard's PNG to ``target`` (an empty file when the
    clipboard holds no picture)."""
    backslash = chr(92)
    quoted = str(target).replace(backslash, backslash * 2).replace('"', backslash + '"')
    return (
        f'set f to (open for access POSIX file "{quoted}" with write permission)\n'
        "try\n  write (the clipboard as «class PNGf») to f\nend try\nclose access f"
    )


def _linux_png() -> bytes | None:
    if shutil.which("wl-paste"):
        data = _run(["wl-paste", "--no-newline", "--type", "image/png"])
        if data:
            return data
    if shutil.which("xclip"):
        return _run(["xclip", "-selection", "clipboard", "-t", "image/png", "-o"])
    if not shutil.which("wl-paste"):
        raise ClipboardError("reading the clipboard needs wl-paste (Wayland) or xclip (X11)")
    return None
