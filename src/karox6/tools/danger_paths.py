"""Which file or folder a command's argument means, and which ones must not be deleted."""

from __future__ import annotations

import ntpath
import posixpath
import re
import tempfile
from pathlib import Path

_SYSTEM = {
    "/usr",
    "/etc",
    "/bin",
    "/var",
    "/opt",
    "/lib",
    "/boot",
    "/sys",
    "/proc",
    "/dev",
    "/root",
    "/home",
    "/Users",
    "/System",
    "/Library",
}
_DRIVE = re.compile(r"^/([a-zA-Z])(?:/|$)")
_VARIABLE = re.compile(r"\$\{[A-Za-z_][A-Za-z_0-9]*\}|\$[A-Za-z_][A-Za-z_0-9]*")


def resolve(
    value: str, cwd: str, home: str, *, shell: str = "bash", unset_empty: bool = False
) -> str | None:
    """Resolve a target path; None when it depends on unknown variables.

    ``unset_empty`` resolves it as if every unknown variable were unset (empty).
    """
    value = value.strip("'\"").replace("\\", "/")
    value = re.sub(r"^\$\{HOME\}|^\$HOME(?=/|$)|^~(?=/|$)", lambda _: home, value, flags=re.I)
    value = re.sub(r"^\$\{PWD\}|^\$PWD(?=/|$)", lambda _: cwd, value, flags=re.I)
    value = re.sub(
        r"^\$\{TMPDIR\}|^\$TMPDIR(?=/|$)",
        lambda _: tempfile.gettempdir().replace("\\", "/"),
        value,
        flags=re.I,
    )
    if unset_empty and "${" not in _VARIABLE.sub("", value):  # ${X:-y}, ${X:?}: not empty
        value = _VARIABLE.sub("", value)
        if not value:
            return None
    if "$" in value or "%" in value:
        return None
    # Git Bash drive notation and native Windows paths share a representation.
    value = _DRIVE.sub(lambda m: m.group(1).lower() + ":/", value)
    cwd = _DRIVE.sub(lambda m: m.group(1).lower() + ":/", cwd.replace("\\", "/"))
    drives = re.match(r"^[a-zA-Z]:", value) or re.match(r"^[a-zA-Z]:", cwd)
    # Any other /path is Git Bash's own (/tmp, /usr), not one on the current drive.
    if drives and not (shell == "bash" and value.startswith("/")):
        return ntpath.normcase(ntpath.normpath(ntpath.join(cwd, value))).replace("\\", "/")
    # normpath keeps a leading "//"; for rm it is the root all the same.
    return re.sub(r"^//+", "/", posixpath.normpath(posixpath.join(cwd, value)))


class Places:
    """The folders of this run: where things may be deleted and where never."""

    def __init__(self, cwd: Path, workspace: Path, home: Path) -> None:
        self.cwd = str(cwd).replace("\\", "/")
        self.home = resolve(str(home), self.cwd, str(home)) or str(home)
        self.workspace = self.path(str(workspace), self.cwd) or str(workspace)

    def path(
        self, value: str, cwd: str, *, shell: str = "bash", unset_empty: bool = False
    ) -> str | None:
        return resolve(value, cwd, self.home, shell=shell, unset_empty=unset_empty)

    def is_root(self, path: str) -> bool:
        """A drive, the home folder or a folder of the system."""
        drive = re.fullmatch(r"[a-z]:/?", path, re.I)
        return path == "/" or bool(drive) or path == self.home or path in _SYSTEM

    def foreign(self, path: str, cwd: str) -> bool:
        """Neither in the workspace nor in a folder for temporary files."""
        temps = ["/tmp", "/var/tmp", self.path(tempfile.gettempdir(), cwd) or ""]
        return not any(t and _within(path, t) for t in (self.workspace, *temps))


def _within(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip("/") + "/")
