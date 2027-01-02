"""Which model reads the change (fint): a saved provider, one of its models, or another model of
the provider in use."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from karox6.cli_session import default_provider
from karox6.core.config import SessionConfig
from karox6.core.messages import Price
from karox6.core.review import SecondModel
from karox6.credentials import env_key, load_key
from karox6.effort import resolve_effort
from karox6.settings import ENV, load_settings, saved_providers

OFF = ("", "off", "none", "no", "false")


def saved_key(home: Path, name: str, table: dict[str, Any]) -> tuple[str, str | None]:
    """The name of a saved provider's key, and the key. A profile written by hand has no
    ``saved_key``: its own name then, never the unnamed key (that one belongs to whatever an
    older setup saved, maybe another server)."""
    key_name = str(table.get("saved_key") or name)
    env = table.get("api_key_env")
    key = env_key(env) if isinstance(env, str) else None
    return key_name, key or load_key(home, key_name)


def second_model(what: str, config: SessionConfig, first: Any) -> SecondModel | None:
    """``what``: NAME of a saved provider, NAME/MODEL, a MODEL of ``first`` (the provider of the
    first model), or off. The price is the one in that provider's ``[profiles.NAME]``, known for
    the model in it only. Raises ``ValueError`` when that table cannot be used."""
    what = what.strip()
    if what.lower() in OFF:
        return None
    name, _, model = what.partition("/")
    saved = saved_providers()
    if what in saved:
        name, model = what, ""
    table = saved.get(name)
    if table is None:
        url = getattr(first, "base_url", None)
        effort = _effort(None, config.provider_name, what, config, url)
        return SecondModel(None, what, effort)
    from karox6.providers import make_provider

    usual = str(table["model"])
    model = model or usual
    kind, url = _server(table, model)
    _, key = saved_key(config.home, name, table)
    price = None
    # The table's price is that of its own model.
    if model == usual and "price_input" in table and "price_output" in table:
        price = Price(table["price_input"], table["price_output"], table.get("price_cached"))
    effort = _effort(table.get("reasoning_effort"), kind, model, config, url)
    provider: Any = make_provider(kind, base_url=url, api_key=key)
    if key is None and place(provider) == place(first):
        provider.api_key = getattr(first, "api_key", None)
    return SecondModel(provider, model, effort, price)


def _server(table: dict[str, Any], model: str) -> tuple[str, str | None]:
    """The protocol and the address. A profile without an address uses the general one, as with
    ``--profile NAME``, unless it names another protocol than that one speaks."""
    kind, url = table.get("provider"), table.get("base_url")
    if not url:
        usual = load_settings()
        usual.update({k: value for k, env in ENV.items() if (value := os.environ.get(env))})
        general = usual.get("base_url")
        speaks = usual.get("provider") or default_provider(usual.get("model"), general)
        if kind in (None, "", speaks):
            kind, url = kind or usual.get("provider"), general
    url = str(url) if url else None
    return str(kind or default_provider(model, url)), url


def unknown_name(what: str, by: SecondModel | None, first: Any) -> str:
    """What to tell a user who may have mistyped the name of a saved provider; else ""."""
    if by is None or by.provider is not None:
        return ""
    where = getattr(first, "base_url", None) or "the provider in use"
    return f"fint: no saved provider has that name, so {what} is taken as a model of {where}"


def place(provider: Any) -> tuple[type, str]:
    return type(provider), str(getattr(provider, "base_url", "")).rstrip("/")


def _effort(
    chosen: str | None, kind: str, model: str, config: SessionConfig, url: str | None
) -> str | None:
    return resolve_effort(chosen, kind, model, config.model_efforts, url)[0]
