"""Ollama's own API, the only way to say how large the model's window has to be.

Ollama gives a model 4,096 tokens on a graphics card below 24 GB, drops the start of a longer
conversation without a word, and its OpenAI-compatible address goes back to that size with
every request. ``/api/chat`` takes ``num_ctx`` and can refuse instead of dropping."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from karox6.providers.openai_errors import http_error

if TYPE_CHECKING:
    import httpx

WINDOW = 32_768  # room for the instructions, a few files and the reply
LEAST = 16_384  # below it only when the memory holds no more
SIZES = (WINDOW, LEAST, 8_192)
# A model with more than this share beside the graphics card is not brought onto it by a
# smaller window.
BEYOND = 0.25
OWN_FIELDS = ("think", "format", "keep_alive")  # of /api/chat, for --extra-body
CLOUD = (":cloud", "-cloud")  # the end of the names of the models it only passes on
KEEP_ALIVE = "15m"  # a long test run must not cost loading the model again


@dataclass(frozen=True, slots=True)
class OllamaModel:
    root: str
    window: int
    think: tuple[Any, ...] | None  # what the model's switch takes; None: it has none
    away: bool = False  # Ollama's cloud runs it: nothing to load, and every request counts


async def prepare(
    http: httpx.AsyncClient, root: str, model: str, wanted: int | None
) -> OllamaModel:
    """Load ``model`` with a window an agent can work in and say how large it is."""
    about = await _post(http, root, "/api/show", {"model": model})
    facts = about.get("model_info") or {}
    limits = [v for k, v in facts.items() if k.endswith(".context_length") and v]
    most = max(limits, default=max(WINDOW, wanted or 0, _own_window(about)))
    think = None
    if "thinking" in (about.get("capabilities") or []):
        think = tuple((about.get("thinking") or {}).get("values") or (False, True))
    if about.get("remote_host") or model.endswith(CLOUD):
        return OllamaModel(root, min(wanted or most, most), think, away=True)
    if wanted:
        window = min(wanted, most)
        await _load(http, root, model, window)
        return OllamaModel(root, window, think)
    # The user's own setting counts when it is the larger one: in the model's file, or for the
    # whole server, which shows on a model that is loaded.
    now = await _loaded(http, root, model)
    first = min(max(WINDOW, _own_window(about), now.get("context_length") or 0), most)
    sizes = [first, *(s for s in SIZES if s < first)]
    return OllamaModel(root, await _load_largest(http, root, model, sizes), think)


async def _load_largest(http: httpx.AsyncClient, root: str, model: str, sizes: list[int]) -> int:
    """Load ``model`` with the largest window of ``sizes`` that fits, and say which it is.

    A smaller one than the memory holds is taken only when it brings the whole model onto the
    graphics card: some of it can be beside the card whatever the window is (the part that
    reads pictures; on processors with AMX, Ollama 0.40 counted their memory as a card)."""
    largest = None  # that loads
    for window in sizes:
        try:
            await _load(http, root, model, window)
        except Exception as exc:
            if largest:  # it loaded a moment ago
                break
            if window == sizes[-1] or "memory" not in str(exc).lower():
                raise
            continue
        beside = await _beside_card(http, root, model)
        if beside == 0 or (beside is None and not largest):
            return window
        largest = largest or window
        if beside is None:
            break
        if beside > BEYOND or window <= LEAST:
            break
    assert largest is not None  # the last size loads or raises
    if window != largest:
        await _load(http, root, model, largest)
    return largest


async def _post(
    http: httpx.AsyncClient, root: str, path: str, body: dict[str, Any]
) -> dict[str, Any]:
    reply = await http.post(root + path, json=body)
    if reply.status_code >= 400:
        raise http_error(reply.status_code, reply.text, reply.headers)
    data = reply.json()
    if isinstance(data, dict) and data.get("error"):
        raise http_error(500, reply.text, reply.headers)
    return data if isinstance(data, dict) else {}


async def _load(http: httpx.AsyncClient, root: str, model: str, window: int) -> None:
    body = {"model": model, "options": {"num_ctx": window}, "keep_alive": KEEP_ALIVE}
    await _post(http, root, "/api/generate", {**body, "stream": False})


async def _loaded(http: httpx.AsyncClient, root: str, model: str) -> dict[str, Any]:
    reply = await http.get(root + "/api/ps")
    running = (reply.json().get("models") or []) if reply.status_code == 200 else []
    names = (model, f"{model}:latest")
    return next((m for m in running if m.get("name") in names or m.get("model") in names), {})


async def _beside_card(http: httpx.AsyncClient, root: str, model: str) -> float | None:
    """The share of the model that had to leave the graphics card, which makes it several
    times slower; None when no card is used or the server does not say."""
    now = await _loaded(http, root, model)
    size, on_card = now.get("size") or 0, now.get("size_vram") or 0
    return max(1 - on_card / size, 0.0) if size and on_card else None


def _own_window(about: dict[str, Any]) -> int:
    for line in str(about.get("parameters") or "").splitlines():
        name, _, value = line.strip().partition(" ")
        if name == "num_ctx" and value.strip().isdigit():
            return int(value)
    return 0


def native_body(body: dict[str, Any], served: OllamaModel) -> dict[str, Any]:
    """A Chat Completions request as ``/api/chat`` takes it."""
    options: dict[str, Any] = {"num_ctx": served.window, **(body.get("options") or {})}
    if (most := body.get("max_tokens")) is not None:
        options["num_predict"] = most
    if (temperature := body.get("temperature")) is not None:
        options["temperature"] = temperature
    names: dict[str, str] = {}
    out: dict[str, Any] = {
        "model": body["model"],
        "messages": [_message(m, names) for m in body["messages"]],
        "options": options,
        "stream": bool(body.get("stream")),
        "keep_alive": KEEP_ALIVE,
        "truncate": False,  # say that it is too long rather than forget the task
        "shift": False,
    }
    if body.get("tools"):
        out["tools"] = body["tools"]
    think = _think(body.get("reasoning_effort"), served.think)
    if think is not None:
        out["think"] = think
    return out


def _think(effort: str | None, takes: tuple[Any, ...] | None) -> Any:
    if not effort or takes is None:
        return None
    if effort in takes:
        return effort
    if effort == "none":
        return False if False in takes else None
    return True if True in takes else None


def _message(m: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {"role": m["role"], "content": m.get("content") or ""}
    if isinstance(out["content"], list):
        parts = out["content"]
        out["content"] = "\n".join(p["text"] for p in parts if p["type"] == "text")
        urls = [p["image_url"]["url"] for p in parts if p["type"] == "image_url"]
        out["images"] = [url.partition(",")[2] for url in urls]
    if m.get("reasoning_content"):
        out["thinking"] = m["reasoning_content"]
    if m["role"] == "tool":
        out["tool_call_id"] = m["tool_call_id"]
        out["tool_name"] = names.get(m["tool_call_id"], "")
    if m.get("tool_calls"):
        out["tool_calls"] = []
        for call in m["tool_calls"]:
            fn = call["function"]
            names[call["id"]] = fn["name"]
            arguments = json.loads(fn["arguments"])
            out["tool_calls"].append(
                {"id": call["id"], "function": {"name": fn["name"], "arguments": arguments}}
            )
    return out


def as_chunk(data: dict[str, Any], calls_before: int) -> dict[str, Any]:
    """One line of the reply in the form of a Chat Completions chunk."""
    if data.get("error"):
        return {"error": data["error"]}
    message = data.get("message") or {}
    delta: dict[str, Any] = {
        "content": message.get("content"),
        "reasoning_content": message.get("thinking"),
        "tool_calls": [
            {"index": calls_before + n, "id": call.get("id"), "function": call.get("function")}
            for n, call in enumerate(message.get("tool_calls") or [])
        ],
    }
    chunk: dict[str, Any] = {"model": data.get("model"), "choices": [{"index": 0, "delta": delta}]}
    if data.get("done"):
        # "unload" is a model taken away in the middle of its reply: not an end.
        chunk["choices"][0]["finish_reason"] = data.get("done_reason") or "stop"
        chunk["usage"] = {
            "prompt_tokens": data.get("prompt_eval_count"),
            "completion_tokens": data.get("eval_count"),
            "prompt_tokens_details": {"cached_tokens": data.get("prompt_eval_cached_count")},
        }
    return chunk
