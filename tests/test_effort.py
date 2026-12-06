import pytest

from karox6.effort import (
    allowed_text,
    builtin_efforts,
    clean_levels,
    configured_efforts,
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


def test_builtin_levels_come_only_from_the_adapters():
    assert builtin_efforts("openai-chat", "deepseek-v4-1-flash-1017") is None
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


def test_user_rules_beat_builtin_levels():
    rules = {"claude-opus-4-7": ("low", "high")}
    assert supported_efforts("anthropic", "claude-opus-4-7", rules) == ("low", "high")


def test_validation_rejects_a_level_outside_the_list_and_unknown_stays_free():
    rules = {"deep": ("low", "medium", "high", "xhigh")}
    assert validate_effort("HIGH", "openai-chat", "deep", rules) == "high"
    with pytest.raises(ValueError, match="supported: low, medium, high, xhigh"):
        validate_effort("max", "openai-chat", "deep", rules)
    assert validate_effort("anything", "openai-chat", "unlisted") == "anything"
    assert "unknown for this provider/model" in allowed_text("openai-chat", "unlisted")
    assert "low, medium" in allowed_text("openai-chat", "deep", rules)
