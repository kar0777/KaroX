"""What the chat suggests while the user types: commands, their arguments, ``@files``."""

from __future__ import annotations

import contextlib
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from karox6.chat_commands import ARGUMENTS, BUILT_IN_NAMES, COMMAND_ALIASES, rank_commands
from karox6.chat_mentions import MENTION_PREFIX_RE, format_bytes, resolve_mention
from karox6.core.digest import clip
from karox6.tui_text import (
    _plain_text,
)

if TYPE_CHECKING:
    from prompt_toolkit.completion import Completer


class _WorkspaceFiles:
    """Short-lived cache of workspace files for responsive ``@path`` completion."""

    def __init__(self, workspace: Path, ttl_s: float = 2.0) -> None:
        self.workspace = workspace
        self.ttl_s = ttl_s
        self._files: list[str] = []
        self._expires = 0.0

    def list(self) -> list[str]:
        now = time.monotonic()
        if now >= self._expires:
            from karox6.tools.search import _list_files

            try:
                self._files = sorted(_list_files(self.workspace))
            except OSError:
                self._files = []
            done = time.monotonic()  # a listing that takes long is kept longer
            self._expires = done + max(self.ttl_s, 10 * (done - now))
        return self._files


class _Skills:
    """Skills and slash commands for completion, looked up again every 30 s."""

    def __init__(
        self, workspace: Path, home: Path | None, ttl_s: float = 30.0, *, skills: bool = True
    ) -> None:
        self.workspace, self.home, self.ttl_s = workspace, home, ttl_s
        self.skills = skills  # the chat's setting: off, nothing to complete
        self._found: list[Any] = []
        self._expires = 0.0

    def get(self) -> list[Any]:
        if time.monotonic() >= self._expires:
            from karox6.skills import discover, enabled

            try:
                on = self.skills and enabled()
                found = discover(self.workspace, self.home, commands=True) if on else []
            except OSError:
                found = []
            self._found = [s for s in found if f"/{s.name}" not in BUILT_IN_NAMES]
            self._expires = time.monotonic() + self.ttl_s
        return self._found


def _subsequence(needle: str, text: str) -> bool:
    """Every character of ``needle`` occurs in ``text`` in order ("tuiap" in "tui_app")."""
    it = iter(text)
    return all(ch in it for ch in needle)


def match_workspace_files(files: list[str], fragment: str, limit: int = 25) -> list[str]:
    needle = fragment.replace("\\", "/").lower()
    if not needle:
        return files[:limit]
    prefix: list[str] = []
    base_prefix: list[str] = []
    substr: list[str] = []
    fuzzy: list[str] = []
    for rel in files:
        low = rel.lower()
        base = low.rsplit("/", 1)[-1]
        if low.startswith(needle):
            prefix.append(rel)
        elif base.startswith(needle):
            base_prefix.append(rel)
        elif needle in low:
            substr.append(rel)
        elif len(needle) >= 3 and len(fuzzy) < limit and _subsequence(needle, low):
            fuzzy.append(rel)
    return (prefix + base_prefix + substr + fuzzy)[:limit]


def build_completer(
    *, workspace: Path | None = None, home: Path | None = None, skills: bool = True
) -> Completer:
    """Inline prompt_toolkit completer for ``/commands``, command arguments and ``@files``."""
    from prompt_toolkit.completion import CompleteEvent, Completer, Completion
    from prompt_toolkit.document import Document

    ws = workspace or Path.cwd()
    file_cache = _WorkspaceFiles(ws)
    skill_cache = _Skills(ws, home, skills=skills)

    class _ChatCompleter(Completer):
        def get_completions(
            self, document: Document, complete_event: CompleteEvent
        ) -> Iterator[Completion]:
            before = document.text_before_cursor
            if "\n" not in before and before.startswith("/"):
                yield from self._complete_command(before)
                return
            yield from self._complete_mention(before)

        def _complete_command(self, before: str) -> Iterator[Completion]:
            if " " not in before:
                prefix = before.lower()
                for spec in rank_commands(prefix):
                    yield Completion(
                        spec.name,
                        start_position=-len(before),
                        display=spec.usage,
                        display_meta=spec.summary,
                    )
                for skill in skill_cache.get():
                    full = f"/{skill.name}"
                    if prefix != "/" and full.startswith(prefix):
                        yield Completion(
                            full,
                            start_position=-len(before),
                            display=full,
                            display_meta=clip(skill.description, 60),
                        )
                for alias, desc in COMMAND_ALIASES.items():
                    if alias.startswith(prefix) and prefix != "/":
                        yield Completion(
                            alias,
                            start_position=-len(before),
                            display=alias,
                            display_meta=desc,
                        )
                return
            cmd, _, rest = before.partition(" ")
            cmd = cmd.lower()
            if " " in rest.lstrip():
                return
            arg = rest.lstrip()
            low = arg.lower()
            choices = list(ARGUMENTS.get(cmd, ()))
            if cmd == "/resume" and home is not None:
                from karox6.core.store import recent_sessions

                for sid, title in recent_sessions(home, limit=15, workspace=ws):
                    choices.append((sid, _plain_text(title) or "saved session"))
            for value, desc in choices:
                if value.lower().startswith(low):
                    yield Completion(
                        value,
                        start_position=-len(arg),
                        display=value,
                        display_meta=desc,
                    )

        def _complete_mention(self, before: str) -> Iterator[Completion]:
            match = MENTION_PREFIX_RE.search(before)
            if not match:
                return
            quoted = match.group(1) is not None
            fragment = match.group(1) if quoted else (match.group(2) or "")
            token_len = len(fragment) + (2 if quoted else 1)  # includes @ and optional "
            root = ws.resolve()
            for rel in match_workspace_files(file_cache.list(), fragment):
                if '"' in rel or "\n" in rel or "\r" in rel:
                    continue
                resolved, _ = resolve_mention(rel, root, quoted=True)
                if resolved is None:
                    continue
                inserted = f'@"{rel}"' if quoted or any(c.isspace() for c in rel) else f"@{rel}"
                meta = ""
                with contextlib.suppress(OSError):
                    meta = format_bytes(resolved.stat().st_size)
                yield Completion(
                    inserted,
                    start_position=-token_len,
                    display=f"@{rel}",
                    display_meta=meta,
                )

    return _ChatCompleter()
