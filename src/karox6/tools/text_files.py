"""Tell text from binary, and which encoding it is in."""

from __future__ import annotations

import re

from karox6.tools.base import ToolResult
from karox6.tools.proc import best_page, is_utf8

BINARY_PROBE = 8000
# "cafй": a Latin letter beside one of another script, so the page was guessed wrong
_MIXED_WORD = re.compile(r"[A-Za-z][\u0370-\uffff]|[\u0370-\uffff][A-Za-z]")
READ_MAX_FILE_BYTES = 64 * 1024 * 1024  # larger files: grep or a shell slice


def _is_binary(data: bytes) -> bool:
    return b"\0" in data[:BINARY_PROBE] or data.startswith(b"%PDF-")


def _utf16(data: bytes) -> str | None:
    """The codec of a UTF-16 text with a byte order mark (Windows PowerShell's ``>``)."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        codec = "utf-16-le" if data[0] == 0xFF else "utf-16-be"
        try:
            if "\0" not in data[2:].decode(codec):  # not UTF-32, not a binary file
                return codec
        except UnicodeDecodeError:
            pass
    return None


def _code_page(data: bytes, pages: tuple[str, ...] | None = None) -> str | None:
    """The Windows code page of an old text file (a CSV of Excel, a PHP page); None for
    anything that is UTF-8 in part, does not read well or would not be written back the same."""
    if is_utf8(data) or any(not n.isascii() and is_utf8(n) for n in data.split(b"\n")):
        return None
    page = best_page(data, pages)
    if page is None:
        return None
    try:
        text = data.decode(page)
        if text.encode(page) != data or _MIXED_WORD.search(text):
            return None
    except UnicodeError:
        return None
    return page


def _too_large(shown: str, size: int) -> ToolResult:
    return ToolResult(
        f"Error: {shown} is {size // (1024 * 1024)} MB, too large to "
        "read whole; use grep, or shell head/tail/sed -n on the part you need.",
        is_error=True,
    )


def _shown_text(text: str) -> str:
    """Text safe to show and log: bytes kept by surrogateescape become U+FFFD."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return data.decode("utf-8", errors="replace")
