"""Which server addresses are the user's own. Imported before the first frame: keep it light."""

from __future__ import annotations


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
