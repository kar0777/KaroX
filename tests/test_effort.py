import pytest

from karox6.effort import (
    _canonical_effort,
    _effort_facts,
    allowed_text,
    clean_levels,
    configured_efforts,
    default_effort,
    family_for_model,
    resolve_effort,
)
from karox6.effort_families import FAMILIES, UNIVERSAL_EFFORTS


def builtin_efforts(_provider, model, base_url=None):
    family = family_for_model(model, base_url)
    return family.native_levels if family is not None else None


def supported_efforts(provider, model, rules):
    return _effort_facts(provider, model, rules)[0]


def validate_effort(value, provider, model, rules=None):
    return _canonical_effort(value, provider, model, rules)[0]


def test_clean_levels_normalizes_and_rejects_bad_lists():
    assert clean_levels([" Low ", "HIGH", "low"]) == ("low", "high")
    for value in ("high", [], ["high", 3], ["two words"], [""]):
        with pytest.raises(ValueError, match="effort"):
            clean_levels(value)


def test_configured_efforts_match_exact_base_name_and_patterns():
    rules = {
        "deepseek-v4-1-flash-1017": ("low", "medium", "high", "xhigh"),
        "glm-*": ("low", "high"),
    }
    assert configured_efforts(rules, "openrouter/deepseek/deepseek-v4-1-flash-1017") == (
        "low",
        "medium",
        "high",
        "xhigh",
    )
    assert configured_efforts(rules, "zai-org/GLM-5.3-Flash") == ("low", "high")
    assert configured_efforts(rules, "other") is None


def test_every_family_maps_the_whole_universal_scale_to_a_valid_value():
    assert UNIVERSAL_EFFORTS == ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    for family in FAMILIES:
        assert tuple(family.mapping) == UNIVERSAL_EFFORTS, family.key
        for wire in family.mapping.values():
            assert wire in family.native_levels or wire == "none", (family.key, wire)


@pytest.mark.parametrize(
    ("model", "key"),
    [
        ("o3", "openai-o"),
        ("gpt-5", "openai-gpt-5"),
        ("gpt-5.2", "openai-gpt-5-2"),
        ("gpt-6-luna", "openai-gpt-6-luna"),
        ("claude-sonnet-4-5", "claude-4-5"),
        ("claude-sonnet-4.5", "claude-4-5"),
        ("anthropic/claude-sonnet-4.6:free", "claude-4-6"),
        ("claude-opus-4-7", "claude-4-7"),
        ("claude-sonnet-5.5", "claude-sonnet-5-5"),
        ("claude-sonnet-5-6", "claude-5-6"),
        ("anthropic/claude-opus-5.6", "claude-5-6"),
        ("claude-opus-5-5", "claude-opus-5-5"),
        ("gemini-2.5-pro", "gemini-2-5-pro"),
        ("gemini-3-pro-preview", "gemini-3-pro"),
        ("gemini-4-neon", "gemini-4-neon"),
        ("deepseek-chat", "deepseek"),
        ("grok-4.6", "grok-4-6"),
        ("mistral-large-4", "mistral-large-4"),
        ("mistral-medium-3.5:free", "mistral-small-4"),
        ("qwen4", "qwen-3-8"),
        ("kimi-k3", "kimi-k3"),
        ("glm-5.3", "glm-5-3"),
        ("MiniMax-M4", "minimax-m4"),
        ("gpt-oss", "ollama-gpt-oss"),
        ("anthropic/claude-sonnet-5.5", "claude-sonnet-5-5"),
        ("openrouter/deepseek/deepseek-chat", "deepseek"),
    ],
)
def test_family_matching_covers_every_supported_family_and_vendor_prefixes(model, key):
    family = family_for_model(model)
    assert family is not None
    assert family.key == key


def test_openrouter_fallback_needs_an_openrouter_route():
    assert family_for_model("acme/foo") is None
    assert family_for_model("acme/foo", "https://openrouter.ai/api/v1").key == "openrouter"
    assert family_for_model("openrouter/acme/foo").key == "openrouter"
    assert builtin_efforts("openai-chat", "acme/foo", "https://openrouter.ai/api/v1") == (
        UNIVERSAL_EFFORTS
    )


def test_unconfirmed_rows_stay_unknown_instead_of_inventing_levels():
    for model in (
        "gpt-5.5",
        "grok-3-mini",
        "magistral-small",
        "qwen3",
        "kimi-k2.5",
        "hard12-karox6",
    ):
        assert family_for_model(model) is None
        assert builtin_efforts("openai-chat", model) is None


def test_builtin_native_levels_are_model_specific():
    assert builtin_efforts("openai-chat", "gpt-5") == ("minimal", "low", "medium", "high")
    assert builtin_efforts("openai-chat", "deepseek-chat") == ("low", "high", "max")
    assert builtin_efforts("anthropic", "claude-sonnet-5.5") == (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )
    assert builtin_efforts("gemini", "gemini-4-neon") == ("low", "medium", "high", "xhigh")


def test_none_clamps_with_an_explanation_when_thinking_cannot_be_turned_off():
    effort, note = resolve_effort("none", "anthropic", "claude-sonnet-5.5")
    assert effort == "low"
    assert note == "none -> low (Claude Sonnet 5.5 cannot turn thinking off)"

    effort, note = resolve_effort("none", "openai-chat", "gpt-6-astra")
    assert effort == "low"
    assert note == "none -> low (OpenAI GPT-6 Astra cannot turn thinking off)"


@pytest.mark.parametrize(
    ("typed", "wire"), [("minimal", "low"), ("medium", "high"), ("xhigh", "high"), ("ultra", "max")]
)
def test_deepseek_universal_levels_map_to_the_documented_native_levels(typed, wire):
    effort, note = resolve_effort(typed, "openai-chat", "deepseek-chat")
    assert effort == wire
    assert note == f"{typed} -> {wire} (DeepSeek supports low, high, max)"
    assert validate_effort(typed, "openai-chat", "deepseek-chat") == wire


def test_deepseek_none_is_thinking_off_but_off_still_means_provider_default():
    assert resolve_effort("none", "openai-chat", "deepseek-chat") == ("none", None)
    assert resolve_effort("NONE", "openai-chat", "deepseek-chat") == ("none", None)
    assert resolve_effort("off", "openai-chat", "deepseek-chat") == (None, None)
    assert resolve_effort("none", "openai-chat", "other-model") == (None, None)


def test_glm_5_2_none_is_thinking_off_not_the_high_level():
    assert resolve_effort("none", "openai-chat", "glm-5.2") == ("none", None)
    assert validate_effort("none", "openai-chat", "glm-5.2") == "none"


def test_gemini_2_5_pro_none_stays_none_for_the_minimum_budget():
    assert resolve_effort("none", "gemini", "gemini-2.5-pro") == ("none", None)


def test_nearest_level_mappings_for_other_families():
    assert resolve_effort("max", "openai-chat", "o3") == (
        "high",
        "max -> high (OpenAI o-series supports low, medium, high)",
    )
    assert resolve_effort("xhigh", "anthropic", "claude-sonnet-4-6") == (
        "high",
        "xhigh -> high (Claude 4.6 supports low, medium, high, max)",
    )
    assert resolve_effort("medium", "openai-chat", "kimi-k3") == (
        "high",
        "medium -> high (Moonshot Kimi K3 supports low, high, max)",
    )
    assert resolve_effort("minimal", "openai-responses", "gpt-5.1") == (
        "none",
        ("minimal -> none (OpenAI GPT-5.1 supports none, low, medium, high)"),
    )


def test_known_models_reject_words_outside_the_universal_scale():
    with pytest.raises(ValueError, match="supported universal levels"):
        validate_effort("bogus", "openai-chat", "deepseek-chat")


def test_user_rules_beat_builtin_levels():
    rules = {"claude-opus-4-7": ("low", "high")}
    assert supported_efforts("anthropic", "claude-opus-4-7", rules) == ("low", "high")

    deepseek_rules = {"deepseek-chat": ("low", "high")}
    assert supported_efforts("openai-chat", "deepseek-chat", deepseek_rules) == ("low", "high")
    with pytest.raises(ValueError, match="supported: low, high"):
        validate_effort("medium", "openai-chat", "deepseek-chat", deepseek_rules)
    assert resolve_effort("none", "openai-chat", "deepseek-chat", deepseek_rules) == (None, None)


def test_validation_rejects_a_level_outside_the_config_list_and_unknown_stays_free():
    rules = {"deep": ("low", "medium", "high", "xhigh")}
    assert validate_effort("HIGH", "openai-chat", "deep", rules) == "high"
    with pytest.raises(ValueError, match="supported: low, medium, high, xhigh"):
        validate_effort("max", "openai-chat", "deep", rules)
    assert validate_effort("anything", "openai-chat", "unlisted") == "anything"
    assert resolve_effort("anything", "openai-chat", "unlisted") == ("anything", None)
    assert "unknown for this provider/model" in allowed_text("openai-chat", "unlisted")
    assert "values are sent as typed" in allowed_text("openai-chat", "unlisted")
    assert "low · medium" in allowed_text("openai-chat", "deep", rules)


def test_allowed_text_shows_native_levels_default_and_disable_fact():
    text = allowed_text("openai-chat", "deepseek-chat")
    assert "native levels: low · high · max" in text
    assert "default: high" in text
    assert "thinking can be turned off" in text
    sonnet = allowed_text("anthropic", "claude-sonnet-5.5")
    assert "native levels: low · medium · high · xhigh · max" in sonnet
    assert "thinking cannot be turned off" in sonnet


def test_a_model_that_hardly_thinks_unasked_gets_a_level_when_none_was_chosen():
    for model, level in (
        ("glm-5.3-flash", "high"),
        ("zai-org/GLM-5.3-Flash", "high"),
        ("claude-haiku-4-5", "high"),
        ("claude-sonnet-4-6", "high"),
        ("claude-opus-4-8", "high"),
        ("gpt-5.4", "medium"),
    ):
        assert resolve_effort(None, "p", model) == (level, None), model


def test_no_level_is_invented_for_models_that_think_unasked_or_are_unknown():
    for model in ("claude-haiku-5-5", "claude-opus-5-6", "deepseek-v4.1-flash", "own-model"):
        assert resolve_effort(None, "p", model) == (None, None), model


def test_a_choice_of_the_user_beats_the_built_in_default():
    assert resolve_effort("off", "p", "glm-5.3-flash") == (None, None)
    assert resolve_effort("low", "p", "glm-5.3-flash")[0] == "low"
    rules = {"glm-*": ("low", "medium")}  # their own list: KaroX does not guess from it
    assert resolve_effort(None, "p", "glm-5.3-flash", rules) == (None, None)


def test_every_built_in_default_is_a_level_of_its_family():
    from karox6.effort import AGENT_DEFAULTS

    families = {f.key: f for f in FAMILIES}
    for key, level in AGENT_DEFAULTS.items():
        assert families[key].mapping[level] == level


@pytest.mark.parametrize("model", ["claude-sonnet-5-6", "claude-opus-5-6", "claude-opus-5-5"])
def test_the_newest_claude_models_think_at_medium_and_cannot_stop_thinking(model):
    assert default_effort(model) == "medium"
    assert resolve_effort("none", "anthropic", model)[0] == "low"  # "disabled" is a 400
