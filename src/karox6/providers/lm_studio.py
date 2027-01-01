"""LM Studio's own API: a model nobody has loaded yet gets a window an agent can work in.

With the first request LM Studio would load it itself, with 8,192 tokens or fewer."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from karox6.providers.ollama import SIZES, WINDOW

if TYPE_CHECKING:
    import httpx

KEEP_S = 3_600  # without use; as long as LM Studio keeps a model it loads itself


async def load(
    http: httpx.AsyncClient, root: str, entry: dict[str, Any], wanted: int | None
) -> int | None:
    """Load the model with the largest window the memory holds and say how large it is; None
    when this LM Studio cannot, and its first request loads it as before.

    Only for a model that is not loaded: a second call would put a second copy of it into the
    memory, and the window of a loaded one is the user's choice."""
    first = min(wanted or WINDOW, entry.get("max_context_length") or WINDOW)
    body: dict[str, Any] = {"model": entry["id"], "ttl_seconds": KEEP_S}
    for window in (first, *(s for s in SIZES if s < first)):
        body["context_length"] = window
        reply = await http.post(root + "/api/v1/models/load", json=body)
        if reply.status_code == 400 and body.pop("ttl_seconds", None):  # an older one
            reply = await http.post(root + "/api/v1/models/load", json=body)
        if reply.status_code == 200 and '"loaded"' in reply.text:
            return window
        if reply.status_code < 500:
            return None
    return None
