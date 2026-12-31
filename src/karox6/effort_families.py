"""Which reasoning efforts each model family takes, and what they are called there."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

UNIVERSAL_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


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
    match_full: bool = False
    openrouter_only: bool = False
    but: Mapping[str, str] = field(default_factory=dict)

    @property
    def mapping(self) -> dict[str, str]:
        """Every universal effort -> the level it means here: itself, else the next higher
        one there is, else the highest."""
        levels = [name for name in UNIVERSAL_EFFORTS if name in self.native_levels]
        out: dict[str, str] = {}
        for place, name in enumerate(UNIVERSAL_EFFORTS):
            higher = [x for x in levels if UNIVERSAL_EFFORTS.index(x) >= place]
            out[name] = higher[0] if higher else levels[-1]
        if self.can_disable:
            out["none"] = "none"
        return out | dict(self.but)

    def matches(self, model: str) -> bool:
        name = model.strip().lower()
        name = name.removeprefix("openrouter/") if self.match_full else _base_name(name)
        return re.fullmatch(self.pattern, name) is not None


LOW_TO_HIGH = ("low", "medium", "high")
LOW_TO_XHIGH = (*LOW_TO_HIGH, "xhigh")
LOW_TO_MAX = (*LOW_TO_XHIGH, "max")
MINIMAL_TO_HIGH = ("minimal", *LOW_TO_HIGH)
FAMILIES: tuple[EffortFamily, ...] = (
    EffortFamily(
        "openai-o", "OpenAI o-series", r"o(?:1|3|4-mini)(?:-.*)?", LOW_TO_HIGH, "medium", False
    ),
    EffortFamily(
        "openai-gpt-5",
        "OpenAI GPT-5.0",
        r"gpt-5(?:-(?:mini|nano))?(?:-\d{4}-\d{2}-\d{2})?",
        MINIMAL_TO_HIGH,
        "medium",
        False,
    ),
    EffortFamily(
        "openai-gpt-5-2",
        "OpenAI GPT-5.2",
        r"gpt-5\.2(?:-.*)?",
        ("none", "low", "medium", "high", "xhigh"),
        "none",
        True,
        but={"minimal": "none"},
    ),
    EffortFamily(
        "openai-gpt-5-4",
        "OpenAI GPT-5.4",
        r"gpt-5\.4(?:-.*)?",
        ("none", "low", "medium", "high", "xhigh"),
        "none",
        True,
        but={"minimal": "none"},
    ),
    EffortFamily(
        "openai-gpt-5-1",
        "OpenAI GPT-5.1",
        r"gpt-5\.1(?:-.*)?",
        ("none", "low", "medium", "high"),
        "none",
        True,
        but={"minimal": "none"},
    ),
    EffortFamily(
        "openai-gpt-5-3",
        "OpenAI GPT-5.3",
        r"gpt-5\.3(?:-.*)?",
        ("none", "low", "medium", "high"),
        "none",
        True,
        but={"minimal": "none"},
    ),
    EffortFamily(
        "openai-gpt-6-luna",
        "OpenAI GPT-6 Luna",
        r"gpt-6(?:\.\d+)?-luna(?:-.*)?",
        ("none", "low", "medium", "high", "xhigh", "max"),
        "medium",
        True,
    ),
    EffortFamily(
        "openai-gpt-6-astra",
        "OpenAI GPT-6 Astra",
        r"gpt-6(?:\.\d+)?-astra(?:-.*)?",
        LOW_TO_MAX,
        "medium",
        False,
    ),
    EffortFamily(
        "openai-gpt-6-sol",
        "OpenAI GPT-6 Sol",
        r"gpt-6\.[12]-sol(?:-.*)?",
        LOW_TO_MAX,
        "medium",
        False,
    ),
    EffortFamily(
        "claude-4-5",
        "Claude 4.5",
        r"claude-(?:opus|sonnet|haiku)-4[.-]5(?:-.*)?",
        ("minimal", "low", "medium", "high", "xhigh", "max"),
        "off",
        True,
    ),
    EffortFamily(
        "claude-4-6",
        "Claude 4.6",
        r"claude-(?:opus|sonnet)-4[.-]6(?:-.*)?",
        ("low", "medium", "high", "max"),
        "high",
        True,
        but={"xhigh": "high"},
    ),
    EffortFamily(
        "claude-4-7",
        "Claude 4.7/4.8",
        r"claude-(?:opus|sonnet)-4[.-][78](?:-.*)?",
        LOW_TO_MAX,
        "high",
        True,
    ),
    EffortFamily(
        "claude-sonnet-5-5",
        "Claude Sonnet 5.5",
        r"claude-sonnet-5[.-]5(?:-.*)?",
        LOW_TO_MAX,
        "high",
        False,
    ),
    EffortFamily(
        "claude-5-6",
        "Claude 5.6",
        r"claude-(?:opus|sonnet)-5[.-]6(?:-.*)?",
        LOW_TO_MAX,
        "medium",
        False,
    ),
    EffortFamily(
        "claude-fable-5",
        "Claude Fable 5",
        r"claude-fable-5(?:[.-]\d+)?(?:-.*)?",
        LOW_TO_MAX,
        "high",
        False,
    ),
    EffortFamily(
        "claude-opus-5-5",
        "Claude Opus 5.5",
        r"claude-opus-5[.-]5(?:-.*)?",
        LOW_TO_MAX,
        "medium",
        False,
    ),
    EffortFamily(
        "claude-haiku-5",
        "Claude Haiku 5",
        r"claude-haiku-5(?:[.-]\d+)?(?:-.*)?",
        LOW_TO_MAX,
        "medium",
        True,
    ),
    EffortFamily(
        "claude-opus-5",
        "Claude Opus 5",
        r"claude-opus-5(?:[.-]\d+)?(?:-.*)?",
        LOW_TO_MAX,
        "high",
        True,
    ),
    EffortFamily(
        "gemini-2-5-pro",
        "Gemini 2.5 Pro",
        r"gemini-2\.5-pro(?:-.*)?",
        ("minimal", "low", "medium", "high", "xhigh", "max"),
        "dynamic",
        False,
        but={"none": "none"},
    ),
    EffortFamily(
        "gemini-2-5-flash-lite",
        "Gemini 2.5 Flash-Lite",
        r"gemini-2\.5-flash-lite(?:-.*)?",
        UNIVERSAL_EFFORTS,
        "off",
        True,
    ),
    EffortFamily(
        "gemini-2-5-flash",
        "Gemini 2.5 Flash",
        r"gemini-2\.5-flash(?:-.*)?",
        UNIVERSAL_EFFORTS,
        "dynamic",
        True,
    ),
    EffortFamily(
        "gemini-3-pro",
        "Gemini 3 Pro",
        r"gemini-3(?:\.0)?-pro(?:-preview)?(?:-.*)?",
        ("low", "high"),
        "high",
        False,
        but={"medium": "low"},
    ),
    EffortFamily(
        "gemini-3-1-pro",
        "Gemini 3.1 Pro",
        r"gemini-3\.1-pro(?:-preview)?(?:-.*)?",
        LOW_TO_HIGH,
        "high",
        False,
    ),
    EffortFamily(
        "gemini-3-flash",
        "Gemini 3 Flash",
        r"gemini-3(?:\.0)?-flash(?:-preview)?(?:-.*)?",
        MINIMAL_TO_HIGH,
        "high",
        False,
    ),
    EffortFamily(
        "gemini-3-6-flash",
        "Gemini 3.6 Flash",
        r"gemini-3\.6-flash(?:-.*)?",
        MINIMAL_TO_HIGH,
        "medium",
        False,
    ),
    EffortFamily(
        "gemini-3-8-flash",
        "Gemini 3.8 Flash",
        r"gemini-3\.8-flash(?:-.*)?",
        LOW_TO_HIGH,
        "medium",
        False,
    ),
    EffortFamily(
        "gemini-3-flash-lite",
        "Gemini 3 Flash-Lite",
        r"gemini-3\.[15]-flash-lite(?:-.*)?",
        MINIMAL_TO_HIGH,
        "minimal",
        False,
    ),
    EffortFamily(
        "gemini-4-carbon",
        "Gemini 4 Carbon/Argon",
        r"gemini-4-(?:carbon|argon)(?:-.*)?",
        LOW_TO_HIGH,
        "medium",
        False,
    ),
    EffortFamily(
        "gemini-4-neon",
        "Gemini 4 Neon/Hydrogen",
        r"gemini-4-(?:neon|hydrogen)(?:-.*)?",
        LOW_TO_XHIGH,
        "high",
        False,
    ),
    EffortFamily(
        "deepseek",
        "DeepSeek",
        r"deepseek-(?:(?:chat|reasoner|flash)(?:-.*)?|v4(?:[.-]\d+)?(?:-.*)?)",
        ("low", "high", "max"),
        "high",
        True,
        but={"xhigh": "high"},
    ),
    EffortFamily(
        "grok-4-3",
        "xAI Grok 4.3",
        r"grok-4[.-]3(?:-.*)?",
        ("none", "low", "medium", "high"),
        "low",
        True,
    ),
    EffortFamily("grok-4-5", "xAI Grok 4.5", r"grok-4[.-]5(?:-.*)?", LOW_TO_HIGH, "high", False),
    EffortFamily(
        "grok-4-6", "xAI Grok 4.6/4.7", r"grok-4[.-][67](?:-.*)?", LOW_TO_XHIGH, "high", False
    ),
    EffortFamily(
        "mistral-large-4", "Mistral Large 4", r"mistral-large-4(?:-.*)?", LOW_TO_HIGH, "high", False
    ),
    EffortFamily(
        "mistral-small-4",
        "Mistral Small 4 / Medium 3.5",
        r"(?:mistral-small-4|mistral-small-2603|mistral-medium-3[.-]5)(?:-.*)?",
        ("none", "high"),
        None,
        True,
        but={"minimal": "none"},
    ),
    EffortFamily(
        "qwen-3-8",
        "Qwen 3.8 / Qwen 4",
        r"qwen(?:3[.-]8|4)(?:-.*)?",
        ("none", "low", "medium", "xhigh"),
        "xhigh",
        True,
    ),
    EffortFamily(
        "kimi-k3",
        "Moonshot Kimi K3",
        r"kimi-k3(?:[.-]\d+)?(?:-pro)?(?:-.*)?",
        ("low", "high", "max"),
        "max",
        False,
    ),
    EffortFamily("glm-5-2", "Zhipu GLM 5.2", r"glm-5[.-]2(?:-.*)?", ("high", "max"), "max", True),
    EffortFamily(
        "glm-5-3",
        "Zhipu GLM 5.3/5.4",
        r"glm-5(?:[.-]3(?:-flash)?|[.-]4)(?:-.*)?",
        ("low", "high", "max"),
        "max",
        False,
    ),
    EffortFamily(
        "minimax-m3-1",
        "MiniMax M3.1-Flash",
        r"minimax-m3[.-]1-flash(?:-.*)?",
        LOW_TO_MAX,
        None,
        False,
    ),
    EffortFamily("minimax-m4", "MiniMax M4", r"minimax-m4(?:-.*)?", LOW_TO_MAX, "max", False),
    EffortFamily(
        "ollama-gpt-oss", "Ollama gpt-oss", r"gpt-oss(?:-.*)?", LOW_TO_HIGH, "medium", False
    ),
    EffortFamily(
        "openrouter",
        "OpenRouter",
        r"[a-z0-9-]+/[a-z0-9._-]+(?::[a-z0-9-]+)?",
        UNIVERSAL_EFFORTS,
        None,
        True,
        match_full=True,
        openrouter_only=True,
    ),
)


def _base_name(model: str) -> str:
    return model.strip().lower().rsplit("/", 1)[-1].split(":", 1)[0]
