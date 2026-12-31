"""Programs an update runs, stopped with it, and their errors without secrets."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from karox6.tui_text import _plain_text

_LOGIN = re.compile(r"(\b[a-zA-Z][\w+.-]*://)[^/\s@]+@")
_QUERY = re.compile(r"(\bhttps?://[^\s?#'\"]+)[?#][^\s'\"]*")
_ABORT = threading.Event()
_CHILDREN: set[subprocess.Popen[str]] = set()
_CHILDREN_LOCK = threading.Lock()


def _no_secrets(text: str) -> str:
    """``text`` with the addresses in it cut down: no name, password, query or fragment."""
    return _QUERY.sub(r"\1", _LOGIN.sub(r"\1", text))


class UpdateError(RuntimeError):
    """A step failed; the message says what happened and what to do."""


def arm() -> None:
    """A new update starts: abort() only stops the one in flight."""
    _ABORT.clear()


def abort() -> None:
    """Stop a running update now: kill its child process trees (git clone and its
    helpers, pip and its builds) and refuse new ones until the next ``run_update``
    re-arms. Without this a quit or Ctrl+C left the worker thread sitting on 600s/900s
    subprocess timeouts and hung the process."""
    from karox6.tools.proc import kill_tree

    _ABORT.set()
    with _CHILDREN_LOCK:
        children = list(_CHILDREN)
    for proc in children:
        kill_tree(proc.pid)  # every writer dies -> the blocked communicate() sees EOF


def _run(argv: list[str], timeout: float = 120) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.pop("PYTHONPATH", None)  # the target interpreter's own packages, not a source tree
    env["PYTHONIOENCODING"] = "utf-8"
    if _ABORT.is_set():
        raise UpdateError("the update was stopped")
    from karox6.lifetime import join_karox_job
    from karox6.tools.proc import kill_tree

    try:
        join_karox_job()  # Windows: a KaroX that dies hard takes the child with it
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            start_new_session=sys.platform != "win32",  # killpg() needs a group leader
        )
    except OSError as exc:
        raise UpdateError(f"cannot run {argv[0]}: {exc}") from exc
    with _CHILDREN_LOCK:
        _CHILDREN.add(proc)
    if _ABORT.is_set():  # abort() ran while it was starting: it missed this child
        kill_tree(proc.pid)
    try:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            kill_tree(proc.pid)
            proc.wait()
            raise UpdateError(
                f"`{' '.join(argv[:3])} ...` took longer than {timeout:.0f}s"
            ) from exc
        except KeyboardInterrupt:  # Ctrl+C: the child is in its own session, kill it
            kill_tree(proc.pid)
            proc.wait()
            raise
    finally:
        with _CHILDREN_LOCK:
            _CHILDREN.discard(proc)
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _git(cwd: Path, *args: str, what: str = "", check: bool = True, timeout: float = 120) -> str:
    proc = _run(["git", "-C", str(cwd), *args], timeout=timeout)
    if check and proc.returncode != 0:
        raise UpdateError(f"{what or 'git ' + args[0] + ' failed'}:\n{_tail(proc)}")
    return proc.stdout


def _git_ok(cwd: Path, *args: str) -> bool:
    return _run(["git", "-C", str(cwd), *args]).returncode == 0


def _tail(proc: subprocess.CompletedProcess[str], lines: int = 15) -> str:
    text = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip().splitlines()
    # git/pip stderr lands in UpdateError text that is painted raw — no CSI/OSC through.
    return (
        "\n".join(f"  {_no_secrets(_plain_text(line))}" for line in text[-lines:])
        or "  (no output)"
    )


def _remove_tree(path: Path) -> None:
    def unlock(func: Callable[..., Any], target: str, _exc: BaseException) -> None:
        with contextlib.suppress(OSError):
            os.chmod(target, stat.S_IWRITE)  # git's object files are read-only on Windows
            func(target)

    shutil.rmtree(path, onexc=unlock)


def _same_python(python: str | None) -> bool:
    """``python`` is this interpreter. Paths are compared as given: a venv's python is a
    symlink to the base interpreter on POSIX, so resolving would mix the two up."""
    return python is None or os.path.abspath(python) == os.path.abspath(sys.executable)
