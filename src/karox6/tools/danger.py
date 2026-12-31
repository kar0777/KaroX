"""Destructive command detection adapted from claude-code-safety-net.

https://github.com/kenryu42/claude-code-safety-net, MIT, Copyright (c) 2026 J Liew.
Subset: rm.recursive-force-root-or-home, rm.git-metadata,
rm.recursive-force-cwd-self, rm.recursive-force-outside-cwd,
find.delete-git-metadata, find.delete-root-or-home, dd.device-write,
mkfs.device, disk.erase, redirect.block-device, git.push-force,
powershell.remove-item-root-or-home, powershell.remove-item-git-metadata,
powershell.remove-item-cwd-self, cmd.recursive-delete-root-or-home and
cmd.recursive-delete-git-metadata. sql.drop-database is KaroX's own addition.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from karox6.tools.danger_call import Call, DangerMatch, basename, match
from karox6.tools.danger_paths import Places
from karox6.tools.danger_rules import DEVICE, RULES, is_git
from karox6.tools.shell_words import _split_redirections, _substitutions, _Token, _tokenize

_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z_0-9]*=")
_SAYS = {"echo", "printf", "write-output"}


_WRAPPERS = frozenset(
    "sudo doas env command builtin exec nice nohup time timeout xargs".split()  # noqa: SIM905
)
_WITH_VALUE = {
    "-u",
    "--user",
    "-g",
    "--group",
    "-n",
    "-P",
    "-I",
    "-d",
    "--max-args",
    "--max-procs",
    "--signal",
    "-s",
    "-k",
    "--kill-after",
}


class _Checker:
    def __init__(self, places: Places) -> None:
        self.places = places

    def scan(self, text: str, shell: str, cwd: str, depth: int = 0) -> DangerMatch | None:
        if depth > 8:
            return None
        # Single-quoted text is literal; command substitution in double quotes executes.
        for inner in _substitutions(text, shell):
            found = self.scan(inner, shell, cwd, depth + 1) if inner.strip() else None
            if found:
                return found
        tokens = _tokenize(text, shell)
        segments: list[tuple[list[_Token], str]] = []
        part: list[_Token] = []
        separator = ""
        for token in tokens:
            if token.kind == "sep":
                if part:
                    segments.append((part, separator))
                    part = []
                separator = token.value
            else:
                part.append(token)
        if part:
            segments.append((part, separator))
        producer: list[str] = []
        current = cwd
        for raw, sep in segments:
            if sep != "|":
                producer = []
            args, outputs, herestrings = _split_redirections(raw)
            found = self.simple(
                args, shell, current, depth, producer, outputs=outputs, herestrings=herestrings
            )
            if found:
                return found
            if args and basename(args[0]) == "cd" and len(args) > 1:
                current = self.places.path(args[1], current, shell=shell) or current
            producer = args
        return None

    def simple(
        self,
        args: list[str],
        shell: str,
        cwd: str,
        depth: int,
        producer: list[str],
        *,
        outputs: Sequence[str] = (),
        herestrings: Sequence[str] = (),
    ) -> DangerMatch | None:
        args = args[:]
        while args and _ASSIGN.match(args[0]):
            args.pop(0)
        if not args:
            if any(DEVICE.match(t) for t in outputs):
                return match("redirect.block-device", "disk device")
            return None
        if shell == "bash" and "\\" in args[0] and depth < 8:
            # Unquoted, bash drops the backslashes (r\m is rm); quoted, it is a Windows path.
            unescaped = [args[0].replace("\\", ""), *args[1:]]
            found = self.simple(
                unescaped, shell, cwd, depth + 1, producer, outputs=outputs, herestrings=herestrings
            )
            if found:
                return found
        call = Call(args, basename(args[0]), shell, cwd, depth, producer, outputs, herestrings)
        if call.name in _WRAPPERS:
            return self._wrapped(call)
        for rule in (self._inner_shell, self._find):
            if found := rule(call):
                return found
        return next(filter(None, (rule(call, self.places) for rule in RULES)), None)

    def _wrapped(self, call: Call) -> DangerMatch | None:
        """``sudo``, ``timeout``, ``xargs``...: the command they run."""
        args = call.args
        index = 1
        while index < len(args):
            arg = args[index]
            if _ASSIGN.match(arg):
                index += 1
            elif arg in _WITH_VALUE:
                index += 2
            elif arg.startswith("-"):
                index += 1
            else:
                break
        if call.name == "timeout" and index < len(args):
            index += 1
        if (
            call.name == "xargs"
            and index < len(args)
            and call.producer
            and basename(call.producer[0]) in {"echo", "printf"}
        ):
            targets = [
                target
                for target in call.producer[1:]
                if (path := self.places.path(target, call.cwd)) and self.places.is_root(path)
            ]
            rest = [*args[index:], *targets]
        else:
            rest = args[index:]
        if call.depth >= 8:
            return None
        return self.simple(
            rest,
            call.shell,
            call.cwd,
            call.depth + 1,
            [] if call.name == "xargs" else call.producer,
            outputs=call.outputs,
            herestrings=call.herestrings,
        )

    def _inner_shell(self, call: Call) -> DangerMatch | None:
        """``bash -c``, ``cmd /c``, a shell that reads its commands, ``eval``."""
        if call.name == "eval":
            return self.scan(" ".join(call.args[1:]), call.shell, call.cwd, call.depth + 1)
        if call.name not in {"bash", "sh", "zsh", "dash", "ksh", "pwsh", "powershell", "cmd"}:
            return None
        inner_shell = (
            "pwsh"
            if call.name in {"pwsh", "powershell"}
            else "cmd"
            if call.name == "cmd"
            else "bash"
        )
        options = all(arg.startswith(("-", "/")) for arg in call.args[1:])
        if options or re.match(r"-\w*s$", next(iter(call.args[1:]), "")):  # it reads its commands
            said = (
                call.producer[1:] if call.producer and basename(call.producer[0]) in _SAYS else []
            )
            for text in (*said, " ".join(said), *call.herestrings):
                if found := self.scan(text, inner_shell, call.cwd, call.depth + 1):
                    return found
        for i, arg in enumerate(call.args[1:], 1):
            if arg.lower() in {"-c", "-lc", "-command", "/c"} and i + 1 < len(call.args):
                found = self.scan(
                    " ".join(call.args[i + 1 :]), inner_shell, call.cwd, call.depth + 1
                )
                if found:
                    return found
                break
        return None

    def _find(self, call: Call) -> DangerMatch | None:
        """``find -delete`` and ``find -exec``."""
        if call.name != "find":
            return None
        destructive = "-delete" in call.args or any(
            call.args[i] in {"-exec", "-execdir"}
            and i + 1 < len(call.args)
            and basename(call.args[i + 1]) == "rm"
            for i in range(len(call.args))
        )
        if destructive:
            for target in call.args[1:]:
                if target.startswith("-"):
                    break
                path = self.places.path(target, call.cwd)
                if is_git(target):
                    return match("find.delete-git-metadata", target)
                if path and self.places.is_root(path):
                    return match("find.delete-root-or-home", target)
        for i, arg in enumerate(call.args):
            if arg in {"-exec", "-execdir"}:
                command = [arg for arg in call.args[i + 1 :] if arg not in {"\\", ";", "+"}]
                found = (
                    self.simple(command, call.shell, call.cwd, call.depth + 1, [])
                    if call.depth < 8
                    else None
                )
                if found:
                    return found
        return None


def check_command(
    command: str,
    *,
    shell: Literal["bash", "pwsh"] = "bash",
    cwd: Path,
    workspace: Path | None = None,
    home: Path | None = None,
) -> DangerMatch | None:
    """Return the first matching catastrophic rule, or None."""
    places = Places(cwd, workspace or cwd, home or Path.home())
    return _Checker(places).scan(command, shell, places.cwd)
