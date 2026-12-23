"""Built-in reasoning-effort knowledge for model families.

Users write one universal scale (``none`` .. ``max``). A family table says which
named levels the model itself has, what its default is, whether thinking can be
turned off, and the nearest native level for every universal one. Explicit rules
in the user's config still win over this table; models it does not know stay
free-form, as they were before the table existed.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

UNIVERSAL_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
STANDARD_EFFORTS = ("low", "medium", "high", "xhigh", "max")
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


def _mapping(*values: str) -> dict[str, str]:
    if len(values) != len(UNIVERSAL_EFFORTS):
        raise ValueError("an effort mapping must cover the universal scale")
    return dict(zip(UNIVERSAL_EFFORTS, values, strict=True))


def _identity() -> dict[str, str]:
    return {name: name for name in UNIVERSAL_EFFORTS}


@dataclass(frozen=True, slots=True)
class EffortFamily:
    """Documented effort facts for one model family.

    ``native_levels`` are the named levels the family accepts (or, for Anthropic
    4.5 and Gemini 2.5 budget-only models, the named steps KaroX turns into the
    budget the adapter already knows). ``mapping`` covers the whole universal
    scale; its values are the canonical names KaroX stores and adapters send or
    translate. ``pattern`` is matched against the base model name (the part after
    the last slash), lower-cased, unless ``match_full`` is set.
    """

    key: str
    label: str
    pattern: str
    native_levels: tuple[str, ...]
    default: str | None
    can_disable: bool
    mapping: Mapping[str, str]
    match_full: bool = False
    openrouter_only: bool = False

    def matches(self, model: str) -> bool:
        name = model.strip().lower()
        name = name.removeprefix("openrouter/") if self.match_full else _base_name(name)
        return re.fullmatch(self.pattern, name) is not None


_UP_TO_HIGH = _mapping("low", "low", "low", "medium", "high", "high", "high")

FAMILIES: tuple[EffortFamily, ...] = (
    EffortFamily(
        "openai-o",
        "OpenAI o-series",
        r"o(?:1|3|4-mini)(?:-.*)?",
        ("low", "medium", "high"),
        "medium",
        False,
        _UP_TO_HIGH,
    ),
    EffortFamily(
        "openai-gpt-5",
        "OpenAI GPT-5.0",
        r"gpt-5(?:-(?:mini|nano))?(?:-\d{4}-\d{2}-\d{2})?",
        ("minimal", "low", "medium", "high"),
        "medium",
        False,
        _mapping("minimal", "minimal", "low", "medium", "high", "high", "high"),
    ),
    EffortFamily(
        "openai-gpt-5-2",
        "OpenAI GPT-5.2",
        r"gpt-5\.2(?:-.*)?",
        ("none", "low", "medium", "high", "xhigh"),
        "none",
        True,
        _mapping("none", "none", "low", "medium", "high", "xhigh", "xhigh"),
    ),
    EffortFamily(
        "openai-gpt-5-4",
        "OpenAI GPT-5.4",
        r"gpt-5\.4(?:-.*)?",
        ("none", "low", "medium", "high", "xhigh"),
        "none",
        True,
        _mapping("none", "none", "low", "medium", "high", "xhigh", "xhigh"),
    ),
    EffortFamily(
        "openai-gpt-5-1",
        "OpenAI GPT-5.1",
        r"gpt-5\.1(?:-.*)?",
        ("none", "low", "medium", "high"),
        "none",
        True,
        _mapping("none", "none", "low", "medium", "high", "high", "high"),
    ),
    EffortFamily(
        "openai-gpt-5-3",
        "OpenAI GPT-5.3",
        r"gpt-5\.3(?:-.*)?",
        ("none", "low", "medium", "high"),
        "none",
        True,
        _mapping("none", "none", "low", "medium", "high", "high", "high"),
    ),
    EffortFamily(
        "openai-gpt-6-luna",
        "OpenAI GPT-6 Luna",
        r"gpt-6(?:\.\d+)?-luna(?:-.*)?",
        ("none", "low", "medium", "high", "xhigh", "max"),
        "medium",
        True,
        _mapping("none", "low", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "openai-gpt-6-astra",
        "OpenAI GPT-6 Astra",
        r"gpt-6(?:\.\d+)?-astra(?:-.*)?",
        ("low", "medium", "high", "xhigh", "max"),
        "medium",
        False,
        _mapping("low", "low", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "openai-gpt-6-sol",
        "OpenAI GPT-6 Sol",
        r"gpt-6\.[12]-sol(?:-.*)?",
        ("low", "medium", "high", "xhigh", "max"),
        "medium",
        False,
        _mapping("low", "low", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "claude-4-5",
        "Claude 4.5",
        r"claude-(?:opus|sonnet|haiku)-4[.-]5(?:-.*)?",
        ("minimal", "low", "medium", "high", "xhigh", "max"),
        "off",
        True,
        _identity(),
    ),
    EffortFamily(
        "claude-4-6",
        "Claude 4.6",
        r"claude-(?:opus|sonnet)-4[.-]6(?:-.*)?",
        ("low", "medium", "high", "max"),
        "high",
        True,
        _mapping("none", "low", "low", "medium", "high", "high", "max"),
    ),
    EffortFamily(
        "claude-4-7",
        "Claude 4.7/4.8",
        r"claude-(?:opus|sonnet)-4[.-][78](?:-.*)?",
        ("low", "medium", "high", "xhigh", "max"),
        "high",
        True,
        _mapping("none", "low", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "claude-sonnet-5-5",
        "Claude Sonnet 5.5",
        r"claude-sonnet-5[.-]5(?:-.*)?",
        ("low", "medium", "high", "xhigh", "max"),
        "high",
        False,
        _mapping("low", "low", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "claude-fable-5",
        "Claude Fable 5",
        r"claude-fable-5(?:[.-]\d+)?(?:-.*)?",
        ("low", "medium", "high", "xhigh", "max"),
        "high",
        False,
        _mapping("low", "low", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "claude-opus-5-5",
        "Claude Opus 5.5",
        r"claude-opus-5[.-]5(?:-.*)?",
        ("low", "medium", "high", "xhigh", "max"),
        "medium",
        True,
        _mapping("none", "low", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "claude-haiku-5",
        "Claude Haiku 5",
        r"claude-haiku-5(?:[.-]\d+)?(?:-.*)?",
        ("low", "medium", "high", "xhigh", "max"),
        "medium",
        True,
        _mapping("none", "low", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "claude-opus-5",
        "Claude Opus 5",
        r"claude-opus-5(?:[.-]\d+)?(?:-.*)?",
        ("low", "medium", "high", "xhigh", "max"),
        "high",
        True,
        _mapping("none", "low", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "gemini-2-5-pro",
        "Gemini 2.5 Pro",
        r"gemini-2\.5-pro(?:-.*)?",
        ("minimal", "low", "medium", "high", "xhigh", "max"),
        "dynamic",
        False,
        _mapping("none", "minimal", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "gemini-2-5-flash-lite",
        "Gemini 2.5 Flash-Lite",
        r"gemini-2\.5-flash-lite(?:-.*)?",
        ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
        "off",
        True,
        _identity(),
    ),
    EffortFamily(
        "gemini-2-5-flash",
        "Gemini 2.5 Flash",
        r"gemini-2\.5-flash(?:-.*)?",
        ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
        "dynamic",
        True,
        _identity(),
    ),
    EffortFamily(
        "gemini-3-pro",
        "Gemini 3 Pro",
        r"gemini-3(?:\.0)?-pro(?:-preview)?(?:-.*)?",
        ("low", "high"),
        "high",
        False,
        _mapping("low", "low", "low", "low", "high", "high", "high"),
    ),
    EffortFamily(
        "gemini-3-1-pro",
        "Gemini 3.1 Pro",
        r"gemini-3\.1-pro(?:-preview)?(?:-.*)?",
        ("low", "medium", "high"),
        "high",
        False,
        _UP_TO_HIGH,
    ),
    EffortFamily(
        "gemini-3-flash",
        "Gemini 3 Flash",
        r"gemini-3(?:\.0)?-flash(?:-preview)?(?:-.*)?",
        ("minimal", "low", "medium", "high"),
        "high",
        False,
        _mapping("minimal", "minimal", "low", "medium", "high", "high", "high"),
    ),
    EffortFamily(
        "gemini-3-6-flash",
        "Gemini 3.6 Flash",
        r"gemini-3\.6-flash(?:-.*)?",
        ("minimal", "low", "medium", "high"),
        "medium",
        False,
        _mapping("minimal", "minimal", "low", "medium", "high", "high", "high"),
    ),
    EffortFamily(
        "gemini-3-8-flash",
        "Gemini 3.8 Flash",
        r"gemini-3\.8-flash(?:-.*)?",
        ("low", "medium", "high"),
        "medium",
        False,
        _UP_TO_HIGH,
    ),
    EffortFamily(
        "gemini-3-flash-lite",
        "Gemini 3 Flash-Lite",
        r"gemini-3\.[15]-flash-lite(?:-.*)?",
        ("minimal", "low", "medium", "high"),
        "minimal",
        False,
        _mapping("minimal", "minimal", "low", "medium", "high", "high", "high"),
    ),
    EffortFamily(
        "gemini-4-carbon",
        "Gemini 4 Carbon/Argon",
        r"gemini-4-(?:carbon|argon)(?:-.*)?",
        ("low", "medium", "high"),
        "medium",
        False,
        _UP_TO_HIGH,
    ),
    EffortFamily(
        "gemini-4-neon",
        "Gemini 4 Neon/Hydrogen",
        r"gemini-4-(?:neon|hydrogen)(?:-.*)?",
        ("low", "medium", "high", "xhigh"),
        "high",
        False,
        _mapping("low", "low", "low", "medium", "high", "xhigh", "xhigh"),
    ),
    EffortFamily(
        "deepseek",
        "DeepSeek",
        r"deepseek-(?:(?:chat|reasoner|flash)(?:-.*)?|v4(?:[.-]\d+)?(?:-.*)?)",
        ("low", "high", "max"),
        "high",
        True,
        _mapping("none", "low", "low", "high", "high", "high", "max"),
    ),
    EffortFamily(
        "grok-4-3",
        "xAI Grok 4.3",
        r"grok-4[.-]3(?:-.*)?",
        ("none", "low", "medium", "high"),
        "low",
        True,
        _mapping("none", "low", "low", "medium", "high", "high", "high"),
    ),
    EffortFamily(
        "grok-4-5",
        "xAI Grok 4.5",
        r"grok-4[.-]5(?:-.*)?",
        ("low", "medium", "high"),
        "high",
        False,
        _UP_TO_HIGH,
    ),
    EffortFamily(
        "grok-4-6",
        "xAI Grok 4.6/4.7",
        r"grok-4[.-][67](?:-.*)?",
        ("low", "medium", "high", "xhigh"),
        "high",
        False,
        _mapping("low", "low", "low", "medium", "high", "xhigh", "xhigh"),
    ),
    EffortFamily(
        "mistral-large-4",
        "Mistral Large 4",
        r"mistral-large-4(?:-.*)?",
        ("low", "medium", "high"),
        "high",
        False,
        _UP_TO_HIGH,
    ),
    EffortFamily(
        "mistral-small-4",
        "Mistral Small 4 / Medium 3.5",
        r"(?:mistral-small-4|mistral-small-2603|mistral-medium-3[.-]5)(?:-.*)?",
        ("none", "high"),
        None,
        True,
        _mapping("none", "none", "high", "high", "high", "high", "high"),
    ),
    EffortFamily(
        "qwen-3-8",
        "Qwen 3.8 / Qwen 4",
        r"qwen(?:3[.-]8|4)(?:-.*)?",
        ("none", "low", "medium", "xhigh"),
        "xhigh",
        True,
        _mapping("none", "low", "low", "medium", "xhigh", "xhigh", "xhigh"),
    ),
    EffortFamily(
        "kimi-k3",
        "Moonshot Kimi K3",
        r"kimi-k3(?:[.-]\d+)?(?:-pro)?(?:-.*)?",
        ("low", "high", "max"),
        "max",
        False,
        _mapping("low", "low", "low", "high", "high", "max", "max"),
    ),
    EffortFamily(
        "glm-5-2",
        "Zhipu GLM 5.2",
        r"glm-5[.-]2(?:-.*)?",
        ("high", "max"),
        "max",
        True,
        _mapping("none", "high", "high", "high", "high", "max", "max"),
    ),
    EffortFamily(
        "glm-5-3",
        "Zhipu GLM 5.3/5.4",
        r"glm-5(?:[.-]3(?:-flash)?|[.-]4)(?:-.*)?",
        ("low", "high", "max"),
        "max",
        False,
        _mapping("low", "low", "low", "high", "high", "max", "max"),
    ),
    EffortFamily(
        "minimax-m3-1",
        "MiniMax M3.1-Flash",
        r"minimax-m3[.-]1-flash(?:-.*)?",
        ("low", "medium", "high", "xhigh", "max"),
        None,
        False,
        _mapping("low", "low", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "minimax-m4",
        "MiniMax M4",
        r"minimax-m4(?:-.*)?",
        ("low", "medium", "high", "xhigh", "max"),
        "max",
        False,
        _mapping("low", "low", "low", "medium", "high", "xhigh", "max"),
    ),
    EffortFamily(
        "ollama-gpt-oss",
        "Ollama gpt-oss",
        r"gpt-oss(?:-.*)?",
        ("low", "medium", "high"),
        "medium",
        False,
        _UP_TO_HIGH,
    ),
    EffortFamily(
        "openrouter",
        "OpenRouter",
        r"[a-z0-9-]+/[a-z0-9._-]+(?::[a-z0-9-]+)?",
        UNIVERSAL_EFFORTS,
        None,
        True,
        _identity(),
        match_full=True,
        openrouter_only=True,
    ),
)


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


def builtin_efforts(
    provider_name: str, model: str, base_url: str | None = None
) -> tuple[str, ...] | None:
    """Documented native levels for ``model``; None where any string may go through."""
    del provider_name  # matching is by model family; the adapter decides the wire shape
    family = family_for_model(model, base_url)
    return family.native_levels if family is not None else None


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


def supported_efforts(
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None = None,
    base_url: str | None = None,
) -> tuple[str, ...] | None:
    """Configured per-model levels, else documented native levels, else unknown."""
    return _effort_facts(provider_name, model, rules, base_url)[0]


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
        if family is None and "none" not in (levels or ()):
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


def validate_effort(
    value: str,
    provider_name: str,
    model: str,
    rules: Mapping[str, Sequence[str]] | None = None,
    base_url: str | None = None,
) -> str:
    """Canonical lowercase effort, or ValueError listing the universal scale."""
    return _canonical_effort(value, provider_name, model, rules, base_url)[0]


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
