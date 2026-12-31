"""The rules: deleting too much, writing to a disk, force-pushing, dropping a database."""

from __future__ import annotations

import re

from karox6.tools.danger_call import Call, DangerMatch, basename, match
from karox6.tools.danger_paths import Places

DEVICE = re.compile(r"^/dev/(?:sd|nvme|hd|vd|xvd|mmcblk|disk)[^/]*$", re.I)
_SQL = re.compile(r"\bdrop\s+(?:database|schema)\b|\bdropDatabase\s*\(", re.I)
_DATABASES = {"psql", "mysql", "mariadb", "sqlcmd", "clickhouse-client", "mongosh", "mongo"}


_WHOLE_DRIVE = re.compile(r"[a-z]:", re.I)


def _glob_base(path: str) -> str:
    return (path[:-2] or "/") if path.endswith("/*") else path


def is_git(path: str) -> bool:
    return path.rstrip("/\\").replace("\\", "/").rsplit("/", 1)[-1].lower() == ".git"


def _flags(args: list[str]) -> tuple[bool, bool]:
    recursive = any(
        a.lower() in {"--recursive", "-recurse", "-r"}
        or (a.startswith("-") and not a.startswith("--") and "r" in a[1:].lower())
        for a in args
    )
    force = any(
        a.lower() in {"--force", "-force"}
        or (a.startswith("-") and not a.startswith("--") and "f" in a[1:].lower())
        for a in args
    )
    return recursive, force


def rm(call: Call, places: Places) -> DangerMatch | None:
    if call.name != "rm" or call.shell != "bash":
        return None
    recursive, force = _flags(call.args[1:])
    for target in call.args[1:]:
        if target.startswith("-"):
            continue
        path = places.path(target, call.cwd)
        if path is not None and (recursive or force) and is_git(target):
            return match("rm.git-metadata", target)
        if not recursive:
            continue
        if path is None:
            # An unset variable expands to nothing: `rm -rf $DIR/` deletes `/`.
            empty = places.path(target, call.cwd, unset_empty=True)
            if empty and places.is_root(_glob_base(empty)):
                return match("rm.recursive-force-root-or-home", target)
            continue
        stripped = target.replace("\\", "/").rstrip("/")
        base = _glob_base(path)
        if places.is_root(base):
            return match("rm.recursive-force-root-or-home", target)
        if stripped in {".", "*", "./*", "..", "$PWD", "${PWD}"} or path == places.workspace:
            return match("rm.recursive-force-cwd-self", target)
        # Judge the resolved path, however it was spelled (~/x, $HOME/x, ../x, /x).
        if places.foreign(path, call.cwd):
            return match("rm.recursive-force-outside-cwd", target)
    return None


def remove_item(call: Call, places: Places) -> DangerMatch | None:
    if call.shell != "pwsh" or call.name not in {"remove-item", "rm", "del", "rd", "rmdir", "ri"}:
        return None
    recursive = any(a.lower() in {"-recurse", "-r"} for a in call.args)
    for target in call.args[1:]:
        if target.startswith("-"):
            continue
        path = places.path(target, call.cwd, shell=call.shell)
        if path is not None and is_git(target):
            return match("powershell.remove-item-git-metadata", target)
        special = target.lower() in {"$home", "${home}", "$env:userprofile", "~"}
        if recursive and (
            special
            or (path and (places.is_root(path) or path.lower() in {"c:/windows", "c:/users"}))
        ):
            return match("powershell.remove-item-root-or-home", target)
        if recursive and (
            target.replace("\\", "/").rstrip("/") in {".", "*", "./*"} or path == places.workspace
        ):
            return match("powershell.remove-item-cwd-self", target)
        if recursive and path and places.foreign(path, call.cwd):
            return match("powershell.remove-item-outside-cwd", target)
    return None


def cmd_delete(call: Call, places: Places) -> DangerMatch | None:
    if call.shell != "cmd" or call.name not in {"rmdir", "rd", "del"}:
        return None
    if not any(a.lower() == "/s" for a in call.args):
        return None
    for target in call.args[1:]:
        if target.lower() in {"/s", "/q", "/f"}:
            continue
        if is_git(target) and call.name != "del":
            return match("cmd.recursive-delete-git-metadata", target)
        path = places.path(target, call.cwd, shell=call.shell)
        if target.lower() == "%userprofile%" or (path and places.is_root(path)):
            return match("cmd.recursive-delete-root-or-home", target)
        if path and places.foreign(path, call.cwd):
            return match("cmd.recursive-delete-outside-cwd", target)
    return None


def disk(call: Call, places: Places) -> DangerMatch | None:
    """Commands and redirections that write to a disk itself."""
    if call.name == "dd" and any(a.startswith("of=") and DEVICE.match(a[3:]) for a in call.args):
        return match("dd.device-write", "disk device")
    if (
        call.name == "mkfs"
        or call.name.startswith("mkfs.")
        or call.name in {"mke2fs", "mkswap", "wipefs", "fdisk", "sfdisk", "parted", "sgdisk"}
    ) and any(a.startswith("/dev/") for a in call.args[1:]):
        return match("mkfs.device", "device")
    if (
        (
            call.name == "diskutil"
            and any(
                a.lower() in {"erasedisk", "erasevolume", "zerodisk", "randomdisk", "secureerase"}
                for a in call.args[1:]
            )
        )
        or (call.name == "format" and any(_WHOLE_DRIVE.fullmatch(a) for a in call.args[1:]))
        or call.name in {"diskpart", "format-volume", "clear-disk", "initialize-disk"}
    ):
        return match("disk.erase", "disk")
    if any(DEVICE.match(t) for t in call.outputs) or (
        call.name == "tee" and any(DEVICE.match(a) for a in call.args[1:])
    ):
        return match("redirect.block-device", "disk device")
    return None


def force_push(call: Call, places: Places) -> DangerMatch | None:
    if call.name == "git" and "push" in call.args[1:]:
        index = call.args.index("push")
        if any(
            a in {"--force", "--force-with-lease", "--force-if-includes", "--mirror"}
            or (a.startswith("-") and not a.startswith("--") and "f" in a[1:])  # -f, -uf
            or a.startswith("--force-with-lease=")
            or a.startswith("+")
            for a in call.args[index + 1 :]
        ):
            return match("git.push-force", "remote repository")
    return None


def drop_database(call: Call, places: Places) -> DangerMatch | None:
    if call.name in _DATABASES and (
        _SQL.search(" ".join(call.args[1:]))
        or _SQL.search(" ".join(call.herestrings))
        or (
            call.producer
            and basename(call.producer[0]) in {"echo", "printf"}
            and _SQL.search(" ".join(call.producer[1:]))
        )
    ):
        return match("sql.drop-database", "database or schema")
    return None


RULES = (rm, remove_item, cmd_delete, disk, force_push, drop_database)
