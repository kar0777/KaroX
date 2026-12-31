"""``@file`` in a message: which file is meant, and its text beside the message."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

from karox6.tools.jobs import incomplete_utf8_tail

if TYPE_CHECKING:
    pass


MENTION_MAX_BYTES = 64 * 1024

MENTION_TOTAL_BYTES = 128 * 1024

_MENTION_RE = re.compile(r'(?:^|(?<=[\s(\[{]))@(?:"([^"]+)"|([^\s"]+))')

MENTION_PREFIX_RE = re.compile(r'(?:^|(?<=[\s(\[{]))@(?:"([^"]*)|([^\s"]*))$')

_MENTION_BINARY_PROBE = 8_000

_TRAILING_PUNCT = ",.;:)]}?!"


@dataclass(slots=True)
class MentionResult:
    text: str
    attached: list[tuple[str, Path, int, bool]]  # (rel_path, abs_path, bytes, truncated)
    warnings: list[str]


def format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def resolve_mention(raw: str, root: Path, *, quoted: bool) -> tuple[Path | None, str | None]:
    """Return (path, warning) for a raw ``@path`` token; (None, None) to ignore."""
    candidates = [raw]
    stripped = raw.rstrip(_TRAILING_PUNCT)
    if not quoted and stripped and stripped != raw:
        candidates.append(stripped)
    for cand in candidates:
        norm = cand.replace("\\", "/")
        path = Path(norm)
        if PureWindowsPath(norm).anchor or ".." in path.parts or (os.name == "nt" and ":" in norm):
            return None, f"skipped @{cand} (outside workspace)"
        try:
            resolved = (root / path).resolve()
            if not resolved.is_relative_to(root):
                return None, f"skipped @{cand} (outside workspace)"
            if resolved.exists():
                return resolved, None
        except (OSError, ValueError) as exc:
            return None, f"skipped @{cand} ({exc})"
    return None, None


def expand_file_mentions(text: str, workspace: Path) -> MentionResult:
    """Attach referenced workspace files (``@path`` or ``@"path with spaces"``) to ``text``."""
    from html import escape

    root = workspace.resolve()
    seen: set[str] = set()
    blocks: list[str] = []
    attached: list[tuple[str, Path, int, bool]] = []
    warnings: list[str] = []
    remaining = MENTION_TOTAL_BYTES

    for match in _MENTION_RE.finditer(text):
        quoted = match.group(1)
        raw = quoted if quoted is not None else match.group(2)
        resolved, warning = resolve_mention(raw, root, quoted=quoted is not None)
        if warning:
            warnings.append(warning)
            continue
        if resolved is None:
            continue
        rel = resolved.relative_to(root).as_posix()
        key = os.path.normcase(rel)
        if key in seen:
            continue
        seen.add(key)
        if remaining <= 0:
            warnings.append(f"skipped @{rel} (attachment budget reached)")
            continue
        cap = min(MENTION_MAX_BYTES, remaining)
        try:
            info = resolved.stat()
            if stat.S_ISDIR(info.st_mode):
                warnings.append(f"skipped @{rel} (directory)")
                continue
            if not stat.S_ISREG(info.st_mode):
                warnings.append(f"skipped @{rel} (not a regular file)")
                continue
            with resolved.open("rb") as stream:
                size = os.fstat(stream.fileno()).st_size
                data = stream.read(max(cap + 1, _MENTION_BINARY_PROBE))
        except OSError as exc:
            warnings.append(f"skipped @{rel} ({exc})")
            continue
        if b"\0" in data[:_MENTION_BINARY_PROBE]:
            warnings.append(f"skipped @{rel} (binary file)")
            continue
        size = max(size, len(data))
        truncated = len(data) > cap
        chunk = data[:cap]
        if truncated:  # do not cut a UTF-8 character in two (it would show as U+FFFD)
            chunk = chunk[: len(chunk) - incomplete_utf8_tail(chunk)]
        remaining -= len(chunk)
        included = len(chunk)
        if chunk.startswith(b"\xef\xbb\xbf"):
            chunk = chunk[3:]
        body = chunk.decode("utf-8", errors="replace").replace("\r\n", "\n")
        note = (
            f"\n... [truncated to {format_bytes(included)} of {format_bytes(size)}; "
            "use read tool for the rest]"
            if truncated
            else ""
        )
        path_attr = escape(rel, quote=True)
        blocks.append(f'<attached_file path="{path_attr}">\n{body}{note}\n</attached_file>')
        attached.append((rel, resolved, size, truncated))

    if not blocks:
        return MentionResult(text=text, attached=[], warnings=warnings)
    return MentionResult(
        text=text.rstrip() + "\n\n" + "\n\n".join(blocks),
        attached=attached,
        warnings=warnings,
    )
