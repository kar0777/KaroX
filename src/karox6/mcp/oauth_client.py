"""Who may sign in: a client's redirect addresses and its published metadata."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import urllib.request
from typing import Any
from urllib.parse import urlsplit

METADATA_MAX_BYTES = 8 * 1024
METADATA_TIMEOUT_S = 5.0


def _redirect_ok(uri: object) -> bool:
    # it goes into the Location header as it is, and urlsplit drops line breaks silently
    if not isinstance(uri, str) or not re.fullmatch(r"[!-~]+", uri):
        return False
    try:
        parts = urlsplit(uri)
        _ = parts.port
    except ValueError:
        return False
    if parts.scheme == "https" and parts.hostname:
        return not parts.fragment
    return parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")


class _Refuse(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # a redirect could lead to an address _public_https refused


def _public_https(url: str) -> bool:
    """An https URL whose host resolves only to public addresses: the server never fetches
    from this machine, the LAN or cloud metadata endpoints on a client's behalf."""
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            return False
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
    except (OSError, ValueError):  # ValueError: a malformed address or port
        return False
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all(ipaddress.ip_address(a).is_global for a in addresses)


def _fetch_client_metadata(url: str) -> dict[str, Any] | None:
    """A client ID metadata document: the client_id is an https URL serving its metadata."""
    if not _public_https(url):
        return None
    try:
        with _NO_REDIRECTS.open(url, timeout=METADATA_TIMEOUT_S) as resp:
            raw = resp.read(METADATA_MAX_BYTES + 1)
        if len(raw) > METADATA_MAX_BYTES:
            return None
        meta = json.loads(raw)
    except Exception:
        return None
    if not isinstance(meta, dict) or meta.get("client_id") != url:
        return None
    uris = meta.get("redirect_uris")
    if not isinstance(uris, list) or not all(map(_redirect_ok, uris)):
        return None
    return {"redirect_uris": uris, "name": str(meta.get("client_name") or urlsplit(url).hostname)}


_NO_REDIRECTS = urllib.request.build_opener(_Refuse)
