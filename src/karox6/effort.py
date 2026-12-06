"""Which reasoning-effort levels a model accepts.

The wire value is only a string, and OpenAI-compatible servers differ in what they
accept. KaroX therefore validates only what it knows: explicit per-model rules from the
user's config first, then documented provider facts. Unknown stays unknown: a value is
sent as typed, with the chat saying so.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping, Sequence
from typing import Any

STANDARD_EFFORTS = ("low", "medium", "high", "xhigh", "max")
OFF_VALUES = frozenset({"off", "default", "none"})
DEEPSEEK_EFFORTS = ("none", "low", "high", "max")
DEEPSEEK_ALIASES = {"medium": "high", "xhigh": "max", "minimal": "low"}


def clean_levels(value: Any) -> tuple[str, ...]:
    """A TOML effort list as canonical lowercase names; ValueError says what is wrong."""
    if not isinstance(value, list | tuple):
        raise ValueError("must be a list of effort names")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("must be a list of effort names")
        name = item.strip().lower()
        if not name or any(c.isspace() for c in name):
            raise ValueError("effort names must be non-empty and contain no whitespace")
        if name not in out:
            out.append(name)
    if not out:
        raise ValueError("must name at least one effort")
    return tuple(out)


def _base_name(model: str) -> str:
    return model.strip().lower().rsplit("/", 1)[-1].split(":", 1)[0]


def _deepseek_chat(provider_name: str, model: str) -> bool:
    return provider_name == "openai-chat" and _base_name(model).startswith("deepseek")


def configured_efforts(
    rules: Mapping[str, Sequence[str]] | None, model: str
) -> tuple[str, ...] | None:
    """The user's rule for ``model`` (exact full/base name first, then fnmatch patterns)."""
    if not rules:
        return None
    full, base = model.strip().lower(), _base_name(model)
    exact: dict[str, Sequence[str]] = {}
    patterns: list[tuple[str, Sequence[str]]] = []
    for key, value in rules.items():
        name = str(key).strip().lower()
        if not name:
            continue
        exact[name] = value
        patterns.append((name, value))
    found: Sequence[str] | None = None
    for key in (full, base):
        if key in exact:
            found = exact[key]
            break
    if found is None:
        for pattern, value in patterns:
            if fnmatch.fnmatchcase(full, pattern) or fnmatch.fnmatchcase(base, pattern):
                found = value
                break
    return clean_levels(list(found)) if found is not None else None


def builtin_efforts(provider_name: str, model: str) -> tuple[str, ...] | None:
    """Documented levels a provider family accepts; None where any string may go through."""
    if _deepseek_chat(provider_name, model):
        return DEEPSEEK_EFFORTS
    if provider_name == "anthropic":
        from karox6.providers.anthropic import effort_levels

        return effort_levels(model)
    if provider_name == "gemini":
        from karox6.providers.gemini import EFFORT_LEVELS

        return EFFORT_LEVELS
    return None


def _effort_facts(
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None,
) -> tuple[tuple[str, ...] | None, Mapping[str, str], str]:
    """Levels, input aliases and the family name for them; user rules disable built-ins."""
    configured = configured_efforts(rules, model)
    if configured is not None:
        return configured, {}, "config"
    if _deepseek_chat(provider_name, model):
        return DEEPSEEK_EFFORTS, DEEPSEEK_ALIASES, "DeepSeek"
    return builtin_efforts(provider_name, model), {}, provider_name


def supported_efforts(
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str, ...] | None:
    """Configured per-model levels, else the adapter's built-in knowledge, else unknown."""
    return _effort_facts(provider_name, model, rules)[0]


def parse_effort(
    value: str | None,
    provider_name: str = "",
    model: str = "",
    rules: Mapping[str, Sequence[str]] | None = None,
) -> str | None:
    """The effort a user asked for; ``off``/``default`` mean the provider default,
    and ``none`` does too except where it is a real level (DeepSeek thinking off)."""
    if value is None:
        return None
    effort = value.strip().lower()
    if not effort or effort in OFF_VALUES - {"none"}:
        return None
    if effort == "none" and "none" not in (supported_efforts(provider_name, model, rules) or ()):
        return None
    return effort


def _canonical_effort(
    value: str,
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None,
) -> tuple[str, str | None]:
    effort = value.strip().lower()
    if not effort or any(c.isspace() for c in effort):
        raise ValueError("reasoning effort must be one non-empty word")
    levels, aliases, label = _effort_facts(provider_name, model, rules)
    canonical = effort
    if levels is not None and effort not in levels:
        canonical = aliases.get(effort, effort)
    if levels is not None and canonical not in levels:
        allowed = ", ".join(levels)
        raise ValueError(
            f"reasoning effort {effort!r} is not supported by {model} on {provider_name} "
            f"(supported: {allowed}; off uses the provider default)"
        )
    if canonical == effort:
        return effort, None
    note = f"{effort} -> {canonical} ({label} supports {', '.join(levels or ())})"
    return canonical, note


def resolve_effort(
    value: str | None,
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str | None, str | None]:
    """The wire effort and an alias note, after applying the off spellings."""
    effort = parse_effort(value, provider_name, model, rules)
    if effort is None:
        return None, None
    return _canonical_effort(effort, provider_name, model, rules)


def validate_effort(
    value: str,
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """Canonical lowercase effort, or ValueError listing what this provider/model accepts."""
    return _canonical_effort(value, provider_name, model, rules)[0]


def allowed_text(
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """What ``/effort`` can accept now, or why KaroX cannot say."""
    levels = supported_efforts(provider_name, model, rules)
    if levels is None:
        return (
            "allowed: unknown for this provider/model "
            "(values are sent as typed; set efforts in config.toml)"
        )
    return f"allowed: {' · '.join(levels)} (off uses the provider default)"
