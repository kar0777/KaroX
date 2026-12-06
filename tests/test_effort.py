import pytest

from karox6.effort import (
    allowed_text,
    builtin_efforts,
    clean_levels,
    configured_efforts,
    resolve_effort,
    supported_efforts,
    validate_effort,
)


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


def test_builtin_levels_include_deepseek_and_openai_stays_unknown():
    for model in (
        "deepseek-chat",
        "openrouter/deepseek-v4-pro",
        "deepseek-ai/DeepSeek-R1:free",
    ):
        assert builtin_efforts("openai-chat", model) == ("none", "low", "high", "max")
    assert builtin_efforts("openai-chat", "gpt-5") is None
    assert builtin_efforts("openai-responses", "gpt-5") is None
    assert builtin_efforts("gemini", "gemini-3-pro") == ("low", "medium", "high", "max")
    assert builtin_efforts("anthropic", "claude-sonnet-4-5") == ("low", "medium", "high", "max")
    assert builtin_efforts("anthropic", "claude-sonnet-4-6") == ("low", "medium", "high", "max")
    assert builtin_efforts("anthropic", "claude-opus-4-7") == (
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    )


@pytest.mark.parametrize(
    ("typed", "wire"),
    [("medium", "high"), ("xhigh", "max"), ("minimal", "low")],
)
def test_deepseek_aliases_map_to_the_documented_levels(typed, wire):
    effort, note = resolve_effort(typed, "openai-chat", "deepseek-chat")
    assert effort == wire
    assert note == f"{typed} -> {wire} (DeepSeek supports none, low, high, max)"
    assert validate_effort(typed, "openai-chat", "deepseek-chat") == wire


def test_deepseek_none_is_a_level_but_stays_an_off_spelling_elsewhere():
    assert resolve_effort("none", "openai-chat", "deepseek-chat") == ("none", None)
    assert resolve_effort("NONE", "openai-chat", "deepseek-chat") == ("none", None)
    assert resolve_effort("none", "openai-chat", "other-model") == (None, None)
    assert resolve_effort("off", "openai-chat", "deepseek-chat") == (None, None)
    with pytest.raises(ValueError, match="supported: none, low, high, max"):
        validate_effort("bogus", "openai-chat", "deepseek-chat")


def test_user_rules_beat_builtin_levels():
    rules = {"claude-opus-4-7": ("low", "high")}
    assert supported_efforts("anthropic", "claude-opus-4-7", rules) == ("low", "high")

    deepseek_rules = {"deepseek-chat": ("low", "high")}
    assert supported_efforts("openai-chat", "deepseek-chat", deepseek_rules) == ("low", "high")
    with pytest.raises(ValueError, match="supported: low, high"):
        validate_effort("medium", "openai-chat", "deepseek-chat", deepseek_rules)
    assert resolve_effort("none", "openai-chat", "deepseek-chat", deepseek_rules) == (None, None)


def test_validation_rejects_a_level_outside_the_list_and_unknown_stays_free():
    rules = {"deep": ("low", "medium", "high", "xhigh")}
    assert validate_effort("HIGH", "openai-chat", "deep", rules) == "high"
    with pytest.raises(ValueError, match="supported: low, medium, high, xhigh"):
        validate_effort("max", "openai-chat", "deep", rules)
    assert validate_effort("anything", "openai-chat", "unlisted") == "anything"
    assert resolve_effort("anything", "openai-chat", "unlisted") == ("anything", None)
    assert "unknown for this provider/model" in allowed_text("openai-chat", "unlisted")
    assert "low · medium" in allowed_text("openai-chat", "deep", rules)
    assert "none · low · high · max" in allowed_text("openai-chat", "deepseek-chat")
