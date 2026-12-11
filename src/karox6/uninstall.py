"""`karox uninstall`: hand over to the uninstall script that ships with the package.

The program cannot remove the files it runs from (Windows locks them), so the script is
copied to a temporary folder and runs after this process exits: on Windows in its own
console window, which waits for KaroX to close; elsewhere it replaces this process. The
same scripts are the one-line uninstallers in the repository root (uninstall.ps1 and
uninstall.sh); the wheel carries them as karox6/installer/.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from importlib import resources
from pathlib import Path


class UninstallError(Exception):
    pass


def script_name() -> str:
    return "uninstall.ps1" if sys.platform == "win32" else "uninstall.sh"


def copy_script() -> Path:
    """The packaged script, copied out of the install that is about to be removed."""
    source = resources.files("karox6") / "installer" / script_name()
    if not source.is_file():  # a source checkout: the scripts sit in the repository root
        source = Path(__file__).resolve().parents[2] / script_name()
    if not source.is_file():
        raise UninstallError(f"this KaroX build has no {script_name()}")
    folder = Path(tempfile.mkdtemp(prefix="karox-uninstall-"))
    target = folder / script_name()
    target.write_bytes(source.read_bytes())
    return target


def command(script: Path, *, yes: bool, keep_data: bool, wait_pid: int) -> list[str]:
    if sys.platform == "win32":
        shell = shutil.which("powershell") or shutil.which("pwsh") or "powershell"
        argv = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
        argv += ["-WaitPid", str(wait_pid)]
        argv += ["-Yes"] if yes else []
        argv += ["-KeepData"] if keep_data else []
        return argv
    return ["sh", str(script)]


def launch(*, yes: bool = False, keep_data: bool = False) -> int:
    """Start the uninstaller; on POSIX this call does not return."""
    script = copy_script()
    env = dict(os.environ)
    if yes:
        env["KAROX_UNINSTALL_YES"] = "1"
    if keep_data:
        env["KAROX_KEEP_DATA"] = "1"
    argv = command(script, yes=yes, keep_data=keep_data, wait_pid=os.getpid())
    if sys.platform == "win32":
        # The launcher (uv's or pip's) keeps Python in a kill-on-close job: the script
        # must leave it, or it dies the moment KaroX exits. A job that forbids leaving
        # refuses the flag; the silent-breakaway kind (the launchers') needs none.
        console = 0x00000010  # CREATE_NEW_CONSOLE
        for flags in (console | 0x01000000, console):  # | CREATE_BREAKAWAY_FROM_JOB
            try:
                # stdin=None on purpose: the new console's own input, for its one question
                # (`karox uninstall` has no stdin reader thread that could hang the start).
                subprocess.Popen(argv, stdin=None, env=env, creationflags=flags, close_fds=True)
                return 0
            except OSError:
                continue
        raise UninstallError("could not start PowerShell for the uninstaller")
    os.execvpe(argv[0], argv, env)  # pragma: no cover - replaces the process
    return 0  # pragma: no cover
