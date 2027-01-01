"""Which server addresses are the user's own. Imported before the first frame: keep it light."""

from __future__ import annotations

import os

OLLAMA_PORT = 11434


def is_local(base_url: str | None) -> bool:
    """A model server on this computer or in the same network: no proxy stands before it, and
    what KaroX asks early costs nothing."""
    import ipaddress
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(base_url or "")
        host, _port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return bool(host) and ("." not in host or host.endswith((".local", ".docker.internal")))


def ollama_address() -> str:
    """Where Ollama listens: OLLAMA_HOST holds a host, a port, both or a whole address."""
    from urllib.parse import urlsplit

    raw = os.environ.get("OLLAMA_HOST", "").strip().rstrip("/").removesuffix("/v1")
    scheme, found, place = raw.rpartition("://")
    try:
        parts = urlsplit(f"//{place}")
        port = parts.port or ({"http": 80, "https": 443}[scheme] if found else OLLAMA_PORT)
    except (KeyError, ValueError):
        return f"http://127.0.0.1:{OLLAMA_PORT}"
    host = parts.hostname or "127.0.0.1"
    if host in ("0.0.0.0", "::"):  # listens everywhere; nobody can be called there
        host = "127.0.0.1"
    host = f"[{host}]" if ":" in host else host
    return f"{scheme or 'http'}://{host}:{port}{parts.path}"


def own_server(base_url: str | None) -> bool:
    """A local server, or an Ollama wherever the user has it: asked for its window, and never
    given the key of another service."""
    from urllib.parse import urlsplit

    if is_local(base_url):
        return True
    try:
        here, there = urlsplit(base_url or ""), urlsplit(ollama_address())
        port = here.port or {"http": 80, "https": 443}.get(here.scheme)
    except ValueError:
        return False
    same = (here.scheme, here.hostname, port) == (there.scheme, there.hostname, there.port)
    return port == OLLAMA_PORT or (same and f"{here.path}/".startswith(f"{there.path}/"))
