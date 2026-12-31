"""Built-in reasoning-effort knowledge for model families.

Users write one universal scale (``none`` .. ``max``). A family table says which
named levels the model itself has, what its default is, whether thinking can be
turned off, and the nearest native level for every universal one. Explicit rules
in the user's config still win over this table; models it does not know stay
free-form, as they were before the table existed.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from karox6.effort_families import FAMILIES, UNIVERSAL_EFFORTS, EffortFamily, base_name
from karox6.providers import is_local

OFF_VALUES = frozenset({"off", "default", "none"})


# Sent when the user chose no level (by family key). Only for families that think little or
# not at all in a request that does not ask for it: an agent on such a model wrote whole
# files unplanned. Every other known family thinks unasked, and is left at its own default.
AGENT_DEFAULTS = {
    "claude-4-5": "high",
    "claude-4-6": "high",
    "claude-4-7": "high",
    "openai-gpt-5-1": "medium",
    "openai-gpt-5-2": "medium",
    "openai-gpt-5-3": "medium",
    "openai-gpt-5-4": "medium",
    # documented default max, but servers differ; max took about five times as long
    "glm-5-3": "high",
}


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


def openrouter_route(model: str, base_url: str | None) -> bool:
    """Whether this request is going through OpenRouter (or names it explicitly)."""
    if model.strip().lower().startswith("openrouter/"):
        return True
    host = (urlsplit(base_url or "").hostname or "").lower()
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def family_for_model(model: str, base_url: str | None = None) -> EffortFamily | None:
    """The built-in family matching ``model``; ``None`` means unknown/free-form.

    Provider prefixes are ignored for family rows: ``anthropic/claude-sonnet-5.5``
    matches the same Claude row as the bare id. The generic OpenRouter row is the
    fallback only on an OpenRouter route, so unknown ids elsewhere do not become
    accidentally validated.
    """
    for family in FAMILIES:
        if family.openrouter_only and not openrouter_route(model, base_url):
            continue
        if family.matches(model):
            return family
    return None


def configured_efforts(
    rules: Mapping[str, Sequence[str]] | None, model: str
) -> tuple[str, ...] | None:
    """The user's rule for ``model`` (exact full/base name first, then fnmatch patterns)."""
    if not rules:
        return None
    full, base = model.strip().lower(), base_name(model)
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


def _effort_facts(
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None,
    base_url: str | None = None,
) -> tuple[tuple[str, ...] | None, EffortFamily | None, str]:
    """Configured or built-in levels, the family behind them, and its display name."""
    configured = configured_efforts(rules, model)
    if configured is not None:
        return configured, None, "config"
    family = family_for_model(model, base_url)
    if family is None:
        return None, None, provider_name
    return family.native_levels, family, family.label


def parse_effort(
    value: str | None,
    provider_name: str = "",
    model: str = "",
    rules: Mapping[str, Sequence[str]] | None = None,
    base_url: str | None = None,
) -> str | None:
    """The universal effort a user asked for.

    ``off`` and ``default`` always mean the provider default. ``none`` does too
    for an unknown model (its old spelling), while on a known family it is the
    universal input that either disables thinking or clamps to its lowest level.
    """
    if value is None:
        return None
    effort = value.strip().lower()
    if not effort or effort in OFF_VALUES - {"none"}:
        return None
    if effort == "none":
        levels, family, _label = _effort_facts(provider_name, model, rules, base_url)
        # A model server of one's own takes it for what it says (Ollama: think false).
        if family is None and "none" not in (levels or ()) and not is_local(base_url):
            return None
    return effort


def _config_canonical(effort: str, model: str, provider_name: str, levels: tuple[str, ...]) -> str:
    """The old exact-list behaviour for a user-configured override."""
    if effort not in levels:
        allowed = ", ".join(levels)
        raise ValueError(
            f"reasoning effort {effort!r} is not supported by {model} on {provider_name} "
            f"(supported: {allowed}; off uses the provider default)"
        )
    return effort


def _canonical_effort(
    value: str,
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None,
    base_url: str | None = None,
) -> tuple[str, str | None]:
    effort = value.strip().lower()
    if not effort or any(c.isspace() for c in effort):
        raise ValueError("reasoning effort must be one non-empty word")
    levels, family, label = _effort_facts(provider_name, model, rules, base_url)
    if family is None:
        if levels is not None:
            return _config_canonical(effort, model, provider_name, levels), None
        return effort, None
    universal = effort
    if universal == "ultra" and family.key == "deepseek":
        universal = "max"
    if universal not in UNIVERSAL_EFFORTS:
        allowed = ", ".join(UNIVERSAL_EFFORTS)
        raise ValueError(
            f"reasoning effort {effort!r} is not supported by {model} on {provider_name} "
            f"(supported universal levels: {allowed}; off uses the provider default)"
        )
    canonical = family.mapping[universal]
    if canonical == effort:
        return effort, None
    if universal == "none" and not family.can_disable:
        reason = f"{label} cannot turn thinking off"
    else:
        reason = f"{label} supports {', '.join(family.native_levels)}"
    return canonical, f"{effort} -> {canonical} ({reason})"


def resolve_effort(
    value: str | None,
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None = None,
    base_url: str | None = None,
) -> tuple[str | None, str | None]:
    """The canonical effort KaroX stores, and a note when it is a nearest-level mapping.

    None means that the user chose nothing: a family in ``AGENT_DEFAULTS`` then gets its
    level there. ``off`` is a choice (the provider default) and stays one."""
    if value is None:
        _levels, family, _label = _effort_facts(provider_name, model, rules, base_url)
        return (AGENT_DEFAULTS.get(family.key) if family is not None else None), None
    effort = parse_effort(value, provider_name, model, rules, base_url)
    if effort is None:
        return None, None
    return _canonical_effort(effort, provider_name, model, rules, base_url)


def default_effort(model: str, base_url: str | None = None) -> str:
    """The level a model uses when a request names none; ``default`` where KaroX does not
    know it, empty without a model."""
    family = family_for_model(model, base_url) if model else None
    return (family.default if family is not None else None) or ("default" if model else "")


def builtin_wire_effort(value: str | None, model: str, base_url: str | None = None) -> str | None:
    """Map a universal value through the built-in table for direct adapter use.

    Values outside the universal scale are returned unchanged: they may come from
    a user override, and unknown models keep their pass-through behaviour.
    """
    if value is None:
        return None
    effort = value.strip().lower()
    if effort not in UNIVERSAL_EFFORTS and effort != "ultra":
        return value
    family = family_for_model(model, base_url)
    if family is None:
        return effort
    universal = "max" if effort == "ultra" and family.key == "deepseek" else effort
    if universal not in UNIVERSAL_EFFORTS:
        return effort
    return family.mapping[universal]


def allowed_text(
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None = None,
    base_url: str | None = None,
) -> str:
    """What ``/effort`` can accept now, or why KaroX cannot say."""
    levels, family, _label = _effort_facts(provider_name, model, rules, base_url)
    if family is None:
        if levels is None:
            return (
                "allowed: unknown for this provider/model "
                "(values are sent as typed; set efforts in config.toml)"
            )
        return f"allowed: {' · '.join(levels)} (off uses the provider default)"
    parts = [
        f"allowed: universal {' · '.join(UNIVERSAL_EFFORTS)}",
        f"native levels: {' · '.join(family.native_levels)}",
    ]
    if family.default:
        parts.append(f"default: {family.default}")
    parts.append(
        "thinking can be turned off" if family.can_disable else "thinking cannot be turned off"
    )
    parts.append("off uses the provider default")
    return "; ".join(parts)
