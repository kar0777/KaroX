"""Which model reads the change (fint): a saved provider, one of its models, or another model of
the provider in use."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from karox6.core.config import SessionConfig
from karox6.core.messages import Price
from karox6.core.review import SecondModel
from karox6.credentials import load_key
from karox6.effort import resolve_effort
from karox6.settings import saved_providers


def saved_key(home: Path, name: str, table: dict[str, Any]) -> tuple[str, str | None]:
    """The name of a saved provider's key, and the key. A profile written by hand has no
    ``saved_key``: its own name then, never the unnamed key (that one belongs to whatever an
    older setup saved, maybe another server)."""
    key_name = str(table.get("saved_key") or name)
    env = table.get("api_key_env")
    key = os.environ.get(env) if isinstance(env, str) and env else None
    return key_name, key or load_key(home, key_name)


def second_model(what: str, config: SessionConfig, provider: Any) -> SecondModel:
    """``what``: NAME of a saved provider, NAME/MODEL, or a MODEL of ``provider``, which the
    first model uses. The price is the one in that provider's ``[profiles.NAME]``."""
    name, _, model = what.partition("/")
    saved = saved_providers()
    table = saved.get(what) or saved.get(name)
    if table is None:
        kind, url = config.provider_name, getattr(provider, "base_url", None)
        return SecondModel(None, what, _effort(None, kind, what, config, url))
    if what in saved:
        name, model = what, ""
    model = model or str(table["model"])
    kind, url = str(table.get("provider") or "openai-chat"), table.get("base_url") or None
    from karox6.providers import make_provider

    _, key = saved_key(config.home, name, table)
    if key is None and url and url == getattr(provider, "base_url", None):
        key = getattr(provider, "api_key", None)
    price = None
    if "price_input" in table and "price_output" in table:
        price = Price(table["price_input"], table["price_output"], table.get("price_cached"))
    effort = _effort(table.get("reasoning_effort"), kind, model, config, url)
    return SecondModel(make_provider(kind, base_url=url, api_key=key), model, effort, price)


def _effort(
    chosen: str | None, kind: str, model: str, config: SessionConfig, url: str | None
) -> str | None:
    return resolve_effort(chosen, kind, model, config.model_efforts, url)[0]
