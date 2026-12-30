"""Setup inside the chat: pick a provider (a saved one or a new one), a model and the key.

Every provider set up here is kept as ``[profiles.NAME]`` in config.toml (provider,
base_url, model, the name of its saved key) and becomes the default, so `karox` alone
opens the chat with it, and `/provider` or `/setup` switch back to an earlier one without
typing anything again. Each provider's key goes to its own protected credentials file. The
model is picked from the provider's own list when the server has one.
"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from karox6.credentials import load_key, save_key
from karox6.providers.catalog import CatalogError, columns, fetch, pick
from karox6.settings import save_provider, saved_providers

ReadLine = Callable[[str], Awaitable[str]]
Write = Callable[[str], None]
Lister = Callable[[str, str, str | None], Awaitable[list[Any]]]  # names or ModelEntry
Picker = Callable[..., Awaitable[str | None]]  # (title, items, current, notes=...)
Busy = Callable[[str], AbstractContextManager[Any]]  # the chat's activity line

SHOW_ALL = 300  # a list this long is printed whole; a longer one is filtered by typing


@dataclass(frozen=True)
class Preset:
    label: str
    name: str  # the saved provider's name ("" = from the URL)
    provider: str
    base_url: str
    model: str  # "" = ask
    key_url: str = ""  # where to get a key ("" = not known)
    keyless: bool = False  # a server on this computer: no key to ask for


PRESETS = (
    Preset(
        "ReformBoss - DeepSeek V4.1 Flash",
        "reformboss",
        "openai-chat",
        "https://api.reformboss.com/v1",
        "deepseek-v4.1-flash-1017",
    ),
    Preset(
        "DeepSeek (official API)",
        "deepseek",
        "openai-chat",
        "https://api.deepseek.com/v1",
        "deepseek-chat",
        "https://platform.deepseek.com/api_keys",
    ),
    Preset(
        "OpenAI",
        "openai",
        "openai-chat",
        "https://api.openai.com/v1",
        "",
        "https://platform.openai.com/api-keys",
    ),
    Preset(
        "OpenRouter",
        "openrouter",
        "openai-chat",
        "https://openrouter.ai/api/v1",
        "",
        "https://openrouter.ai/keys",
    ),
    Preset(
        "Mistral",
        "mistral",
        "openai-chat",
        "https://api.mistral.ai/v1",
        "",
        "https://console.mistral.ai/api-keys",
    ),
    Preset(
        "Anthropic",
        "anthropic",
        "anthropic",
        "https://api.anthropic.com",
        "",
        "https://console.anthropic.com/settings/keys",
    ),
    Preset(
        "Google Gemini",
        "gemini",
        "gemini",
        "https://generativelanguage.googleapis.com",
        "",
        "https://aistudio.google.com/apikey",
    ),
    Preset(
        "Ollama on this computer (no key)",
        "ollama",
        "openai-chat",
        "http://127.0.0.1:11434/v1",
        "",
        keyless=True,
    ),
    Preset("Other OpenAI-compatible server", "", "openai-chat", "", ""),
)

# First start only: no provider, no key. ChatGPT or Claude in the browser does the
# thinking and works in this folder through /bridge.
BRIDGE_ONLY_LABEL = "No API key: use ChatGPT or Claude in the browser (/bridge)"


@dataclass(frozen=True)
class _Talk:
    """How the setup asks and answers."""

    read_line: ReadLine
    read_secret: ReadLine
    write: Write
    home: Path
    lister: Lister | None
    picker: Picker | None = None  # the full-screen list picker, when there is one
    busy: Busy | None = None  # shows a slow step on the chat's activity line


@dataclass
class Choice:
    provider: str
    base_url: str
    model: str
    key: str | None
    name: str = ""  # the saved key's name (credentials-<name>); "" = the unnamed one
    key_env: str = ""  # the variable the profile takes its key from instead
    bridge_only: bool = False  # no model here: ChatGPT or Claude works through /bridge


BRIDGE_ONLY = Choice("", "", "", None, bridge_only=True)


async def run_setup(
    read_line: ReadLine,
    read_secret: ReadLine,
    write: Write,
    home: Path,
    *,
    lister: Lister | None = None,
    picker: Picker | None = None,
    offer_bridge: bool = False,
    busy: Busy | None = None,
) -> Choice | None:
    """Ask, save and return the choice; None when the user leaves with an empty answer.
    ``offer_bridge``: list the no-key way too (it returns BRIDGE_ONLY)."""
    saved = saved_providers()
    entries: list[tuple[str, Any]] = []
    labels: list[str] = []
    for name, table in saved.items():
        entries.append(("saved", name))
        labels.append(f"{name}: {table['model']} ({_host(table)})")
    for p in PRESETS:
        entries.append(("preset", p))
        labels.append(f"+ {p.label}")
    if offer_bridge:
        entries.append(("bridge", None))
        labels.append(f"+ {BRIDGE_ONLY_LABEL}")
        write(
            "\nWelcome to KaroX! First: which model should do the work?\n"
            "Pick a provider and paste its API key. No key? Take the last line:\n"
            "ChatGPT or Claude in the browser works here. /setup changes this later.\n"
        )
    if picker is not None:
        picked = await picker("Provider", labels, labels[0] if saved else None)
        if picked is None or picked not in labels:
            write("setup cancelled\n")
            return None
        kind, item = entries[labels.index(picked)]
    else:
        write("\nSet up KaroX: choose where the model runs.\n")
        if saved:
            write("Saved:\n")
        for i, label in enumerate(labels, 1):
            if saved and i == len(saved) + 1:
                write("New:\n")
            write(f"  {i}. {label.removeprefix('+ ')}\n")
        answer = (await read_line("Number [1]: ")).strip() or "1"
        if not answer.isdigit() or not 1 <= int(answer) <= len(entries):
            write("setup cancelled\n")
            return None
        kind, item = entries[int(answer) - 1]
    if kind == "bridge":
        return BRIDGE_ONLY
    talk = _Talk(read_line, read_secret, write, home, lister, picker, busy)
    if kind == "saved":
        return await _saved(talk, item, saved[item])
    return await _new(talk, item)


async def _saved(talk: _Talk, name: str, table: dict[str, Any]) -> Choice | None:
    home, write = talk.home, talk.write
    provider = str(table.get("provider") or "openai-chat")
    base_url = str(table.get("base_url") or "")
    # A profile written by hand has no key name: its own name, never the unnamed key.
    key_name = str(table.get("saved_key") or name)
    key_env = str(table.get("api_key_env") or "")
    key = os.environ.get(key_env) or None if key_env else None
    if key is None:
        key, key_env = load_key(home, key_name), ""
    if key is None and not table.get("api_key_env") and not _on_this_computer(base_url):
        key = (await talk.read_secret("API key (hidden; Enter to skip): ")).strip() or None
        if key:
            save_key(home, key, key_name)
    model = await _model(talk, provider, base_url, key, str(table["model"]))
    if model is None:
        return None
    save_provider(name, {**table, "model": model, "saved_key": key_name})
    write(f"saved: {name}, model {model}. Next time just run: karox\n\n")
    return Choice(provider, base_url, model, key, key_name, key_env)


async def _new(talk: _Talk, preset: Preset) -> Choice | None:
    home, write = talk.home, talk.write
    base_url = preset.base_url
    if not base_url:
        base_url = (await talk.read_line("Server URL (e.g. http://127.0.0.1:11434/v1): ")).strip()
        while base_url and (wrong := _wrong_url(base_url)):
            base_url = (await talk.read_line(f"  {wrong}\nServer URL: ")).strip()
        if not base_url:
            write("setup cancelled\n")
            return None
    name = preset.name
    if not name:  # the user's own server: they say what to call it
        guess = _free_name(_name_for(base_url), base_url)
        typed = (await talk.read_line(f"Name for this provider [{guess}]: ")).strip()
        name = _clean_name(typed) or guess
    key_name = _key_name(home, name, base_url, preset=bool(preset.name) and not preset.keyless)
    old = None if preset.keyless else load_key(home, key_name)
    key = old
    if not preset.keyless:
        ask = "API key (hidden; Enter keeps the saved one): "
        if not old:
            ask = "API key (hidden; Enter to skip): "
            if preset.key_url:
                write(f"Get a key at {preset.key_url}\n")
        key = (await talk.read_secret(ask)).strip() or old
    model = await _model(talk, preset.provider, base_url, key, preset.model)
    if model is None:
        return None
    if key and key != old:
        where = save_key(home, key, key_name)
        write(f"key saved (encrypted for your user) in {where}\n")
    # Always its own key name, also with no key yet: the unnamed key (another provider's,
    # from an older setup) must never be sent here.
    values = {"provider": preset.provider, "base_url": base_url, "model": model}
    save_provider(name, {**values, "saved_key": key_name})
    write(f"saved: {name}, model {model}. Next time just run: karox\n\n")
    return Choice(preset.provider, base_url, model, key, key_name)


async def _model(
    talk: _Talk, provider: str, base_url: str, key: str | None, default: str
) -> str | None:
    """The model: picked from the provider's list when it has one, else typed."""
    write = talk.write
    models: list[str] = []
    notes: dict[str, str] = {}
    try:
        if talk.busy is None:
            write("asking the provider for its models...\n")
        with talk.busy("asking the provider for its models") if talk.busy else nullcontext():
            models, notes = await fetch(provider, base_url, key, talk.home, talk.lister)
    except CatalogError as exc:
        write(f"  no list ({exc}); type the model's name\n")
    if models:
        if talk.picker is not None:
            picked = await talk.picker("Model", models, default or None, notes=notes)
            if picked is None:
                write("setup cancelled\n")
            return picked
        _show(write, models, default)
        write(f"  {len(models)} models: a number, a name or part of one\n")
    for _ in range(10):
        prompt = f"Model [{default}]: " if default else "Model: "
        typed = (await talk.read_line(prompt)).strip()
        if not typed:
            if default:
                return default
            write("setup cancelled\n")
            return None
        if not models:
            return typed
        chosen, matches = pick(models, typed)
        if chosen:
            return chosen
        if not matches:
            write(f"  {typed} is not in the provider's list; using it as typed\n")
            return typed
        if len(matches) == 1:
            return matches[0]
        models = matches
        _show(write, models, default)
    write("setup cancelled\n")
    return None


def _show(write: Write, models: list[str], default: str) -> None:
    for line in columns(models[:SHOW_ALL], mark=default):
        write(line + "\n")
    if len(models) > SHOW_ALL:
        write(f"  ... {len(models) - SHOW_ALL} more; type part of a name\n")


def _clean_name(text: str) -> str:
    """A provider name that works as a profile and a file name: letters, digits, - and _."""
    return "-".join("".join(c if c.isalnum() or c in "-_" else " " for c in text).split()).lower()


def _on_this_computer(base_url: str) -> bool:
    """A server on this computer (Ollama, LM Studio): it takes no key."""
    host = urlsplit(base_url if "//" in base_url else f"//{base_url}").hostname or ""
    return host.lower() in ("localhost", "127.0.0.1", "::1")


def _wrong_url(base_url: str) -> str:
    """What is wrong with a typed address, or ""."""
    try:
        parts = urlsplit(base_url if "//" in base_url else f"//{base_url}")
        _ = parts.port
    except ValueError as exc:
        return f"not a server address: {exc}"
    return "" if parts.hostname else "not a server address: it names no host"


def _same_server(table: dict[str, Any], base_url: str) -> bool:
    """The same address, path included: two teams can share a gateway's host, not a key."""

    def parts(url: str) -> tuple[str, str, str]:
        split = urlsplit(url if "//" in url else f"//{url}")
        return split.scheme.lower(), split.netloc.lower(), split.path.rstrip("/")

    return parts(str(table.get("base_url") or "")) == parts(base_url)


def _free_name(guess: str, base_url: str) -> str:
    """``guess``, numbered when another server is saved under that name."""
    saved = saved_providers()
    name, number = guess, 1
    while name in saved and not _same_server(saved[name], base_url):
        number += 1
        name = f"{guess}-{number}"
    return name


def _key_name(home: Path, name: str, base_url: str, *, preset: bool) -> str:
    """The name the key of this server is kept under: never one that holds the key of
    another server, which would then be sent here."""
    saved = saved_providers()
    own = saved.get(name)
    if own is not None and _same_server(own, base_url):
        return str(own.get("saved_key") or name)
    if own is None and preset:
        return name
    used = {str(table.get("saved_key") or other) for other, table in saved.items()}
    key_name, number = name, 1
    while key_name in used or load_key(home, key_name):
        number += 1
        key_name = f"{name}-{number}"
    return key_name


def _host(table: dict[str, Any]) -> str:
    url = str(table.get("base_url") or "")
    return urlsplit(url).netloc or url or str(table.get("provider") or "")


def _name_for(base_url: str) -> str:
    """A saved provider's name from its URL: inference.dahl.global -> dahl,
    http://localhost:11434/v1 -> localhost-11434."""
    parts = urlsplit(base_url if "//" in base_url else f"//{base_url}")
    host = (parts.hostname or "server").lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        return f"localhost-{parts.port}" if parts.port else "localhost"
    labels = [x for x in host.split(".") if x not in ("api", "www", "inference")]
    if not labels:
        return "server"
    return labels[-2] if len(labels) >= 2 else labels[0]
