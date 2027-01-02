"""API keys saved by the chat's setup (`/key`), for when no environment variable holds one.

Each saved provider has its own key (``credentials-<name>``); ``credentials`` is the one
of a setup without a name (older versions saved only that one).

Kept in <home>/credentials: on Windows encrypted with DPAPI for the current user (another
account or machine cannot read it), elsewhere as a file only the owner may read. The key
never goes to config.toml, the command line or the logs.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import re
import sys
from pathlib import Path
from typing import Any

FILE = "credentials"


def key_path(home: Path, name: str = "") -> Path:
    """``credentials`` for no name, ``credentials-<name>`` for a plain name; any other name
    (dots, capitals, Cyrillic...) gets a hash of itself, so two names never share a file."""
    if not name:
        return home / FILE
    if re.fullmatch(r"[a-z0-9_-]+", name):
        return home / f"{FILE}-{name}"
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-") or "provider"
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:10]
    return home / f"{FILE}-{slug}-{digest}"


def save_key(home: Path, key: str, name: str = "") -> Path:
    path = key_path(home, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    blob = _protect(key.encode("utf-8"))
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(blob)
    os.replace(tmp, path)
    return path


_taken: dict[str, str] = {}  # variable -> the key that stood in it


def env_key(name: str | None) -> str | None:
    """The key in an environment variable. It leaves the environment, which the agent's shell
    commands inherit, and is kept here for another provider that names the same variable."""
    if not name:
        return None
    if key := os.environ.pop(name, None):
        _taken[name] = key
    return _taken.get(name)


def shown_key(name: str) -> str | None:
    """``env_key`` that leaves the variable where it is."""
    return os.environ.get(name) or _taken.get(name)


def load_key(home: Path, name: str = "") -> str | None:
    try:
        blob = key_path(home, name).read_bytes()
    except OSError:
        return None
    with contextlib.suppress(Exception):
        key = _unprotect(blob).decode("utf-8").strip()
        return key or None
    return None


def _protect(data: bytes) -> bytes:
    if sys.platform == "win32":
        return b"dpapi:" + base64.b64encode(_dpapi(data, encrypt=True))
    return b"plain:" + base64.b64encode(data)


def _unprotect(blob: bytes) -> bytes:
    kind, _, body = blob.partition(b":")
    raw = base64.b64decode(body)
    if kind == b"dpapi":
        return _dpapi(raw, encrypt=False)
    if kind == b"plain":
        return raw
    raise ValueError("unknown credentials format")


def _dpapi(data: bytes, *, encrypt: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    windll: Any = getattr(ctypes, "windll")  # noqa: B009 - Windows only
    crypt32 = windll.crypt32
    kernel32 = windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    src = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = Blob()
    call = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    ok = call(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(out))  # UI_FORBIDDEN
    if not ok:
        raise OSError("DPAPI failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)
