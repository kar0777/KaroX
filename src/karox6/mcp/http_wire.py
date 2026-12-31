"""HTTP/1.1 requests and responses on an asyncio stream."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

MAX_HEADERS = 100
_UNIQUE_HEADERS = frozenset({"content-length", "transfer-encoding", "authorization", "host"})
_REASONS = {
    200: "OK",
    202: "Accepted",
    204: "No Content",
    302: "Found",
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
}
MAX_BODY = 4 * 1024 * 1024


class _BadRequest(Exception):
    pass


async def _line(reader: asyncio.StreamReader) -> bytes:
    """One complete line; a line over the stream limit or cut by EOF is a bad request."""
    try:
        line = await reader.readline()
    except ValueError as exc:  # longer than the stream limit
        raise _BadRequest("line too long") from exc
    if not line.endswith(b"\n"):
        raise _BadRequest("truncated request")
    return line


async def _read_head(reader: asyncio.StreamReader) -> tuple[str, str, dict[str, str]] | None:
    """Request line and headers; None when the client closed the connection between requests."""
    try:
        first = await reader.readline()
    except ValueError as exc:
        raise _BadRequest("line too long") from exc
    if not first:
        return None
    if not first.endswith(b"\n"):
        raise _BadRequest("truncated request")
    parts = first.decode("latin-1").strip().split()
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise _BadRequest(first[:80])
    method, target = parts[0].upper(), parts[1]
    headers: dict[str, str] = {}
    for _ in range(MAX_HEADERS + 1):
        raw = await _line(reader)
        if raw in (b"\r\n", b"\n"):
            break
        text = raw.decode("latin-1").rstrip("\r\n")
        name, sep, value = text.partition(":")
        # No folded lines and no space before the colon (RFC 9112): both enable smuggling.
        if not sep or not name or name != name.strip() or text[0] in " \t":
            raise _BadRequest("malformed header")
        name = name.lower()
        if name in headers:
            if name in _UNIQUE_HEADERS:
                raise _BadRequest(f"repeated {name} header")
            headers[name] += ", " + value.strip()
        else:
            headers[name] = value.strip()
    else:
        raise _BadRequest("too many headers")
    if "transfer-encoding" in headers:
        if headers["transfer-encoding"].lower() != "chunked" or "content-length" in headers:
            raise _BadRequest("unsupported message framing")
    elif not re.fullmatch(r"[0-9]{1,12}", headers.get("content-length", "0")):
        raise _BadRequest("bad content-length")
    return method, target, headers


def _declared_length(headers: dict[str, str]) -> int:
    if "transfer-encoding" in headers:
        return MAX_BODY + 1  # unknown in advance
    return int(headers.get("content-length") or 0)


async def _read_body(reader: asyncio.StreamReader, headers: dict[str, str], limit: int) -> bytes:
    if "transfer-encoding" not in headers:
        length = int(headers.get("content-length") or 0)
        if length > limit:
            raise _BadRequest("body too large")
        return await reader.readexactly(length) if length else b""
    chunks: list[bytes] = []
    total = 0
    while True:
        size_text = (await _line(reader)).split(b";")[0].strip()
        if not re.fullmatch(rb"[0-9a-fA-F]{1,8}", size_text):
            raise _BadRequest("bad chunk size")
        size = int(size_text, 16)
        if size == 0:
            break
        total += size
        if total > limit:
            raise _BadRequest("body too large")
        chunks.append(await reader.readexactly(size))
        if await _line(reader) not in (b"\r\n", b"\n"):
            raise _BadRequest("bad chunk ending")
    for _ in range(MAX_HEADERS + 1):  # trailer fields, up to the empty line
        if await _line(reader) in (b"\r\n", b"\n"):
            return b"".join(chunks)
    raise _BadRequest("too many trailer fields")


def _json(
    status: int, payload: Any, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return status, {**(headers or {}), "Content-Type": "application/json"}, body


def _write_response(
    writer: asyncio.StreamWriter,
    status: int,
    headers: dict[str, str],
    body: bytes,
    *,
    keep_alive: bool,
) -> None:
    lines = [f"HTTP/1.1 {status} {_REASONS.get(status, 'OK')}"]
    merged = {
        **headers,
        "Content-Length": str(len(body)),
        "Cache-Control": "no-store",
        "Connection": "keep-alive" if keep_alive else "close",
    }
    lines += [f"{k}: {v}" for k, v in merged.items()]
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body)
