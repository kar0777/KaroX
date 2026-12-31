"""The summary a shortened conversation starts from."""

from __future__ import annotations

from tests.scripted import ScriptedProvider, Turn
from tests.session_kit import config, finish, run

from karox6.context.compaction import COMPACTION_INSTRUCTION, checkpoint_message
from karox6.core.messages import Message, Price, ToolCall, Usage
from karox6.core.session import Session
from karox6.providers.base import ProviderError


def test_compaction_retries_without_tools_after_a_tool_call(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    provider = ScriptedProvider(
        [Turn(calls=[("glob", {"pattern": "*"})]), Turn(text="checkpoint"), Turn(text="done")]
    )
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    run(session, "continue")
    assert provider.requests[0].tools
    assert provider.requests[1].tools == []
    assert any(m.meta.get("kind") == "compaction" for m in session.messages)


def test_a_checkpoint_the_model_wrapped_in_the_tags_itself_has_them_once():
    text = checkpoint_message("<compacted-summary>\n\n## Goal\n</compacted-summary>", []).content
    assert "<compacted-summary>\n## Goal\n</compacted-summary>\n" in text
    assert text.count("compacted-summary>") == 2


def test_compaction_ignores_a_preamble_before_a_tool_call(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    provider = ScriptedProvider(
        [
            Turn(text="Let me check the file first.", calls=[("glob", {"pattern": "*"})]),
            Turn(text="checkpoint"),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    run(session, "continue")
    assert provider.requests[1].tools == []
    summary = next(m for m in session.messages if m.meta.get("kind") == "compaction")
    assert "checkpoint" in summary.content
    assert "Let me check" not in summary.content


def test_compaction_rejects_a_summary_cut_at_the_limit(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    provider = ScriptedProvider(
        [
            Turn(text="partial summ", finish_reason="length"),
            Turn(text="checkpoint"),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    run(session, "continue")
    summary = next(m for m in session.messages if m.meta.get("kind") == "compaction")
    assert "partial summ" not in summary.content


def test_summary_keeps_every_user_requirement_verbatim(tmp_path):
    later = Message("user", "Do not change the public API; support Python 3.12.")
    messages = (
        [Message("user", "original")]
        + [Message("assistant", "x" * 400) for _ in range(4)]
        + [later]
        + [Message("assistant", "y" * 400) for _ in range(5)]
    )
    provider = ScriptedProvider([Turn(text="checkpoint that forgets it"), Turn(text="done")])
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    run(session, "continue")
    assert any(m.meta.get("kind") == "compaction" for m in session.messages)
    contents = [m.content for m in session.messages if m.role == "user"]
    assert "original" in contents
    assert later.content in contents


def test_a_failed_summary_shrinks_without_the_model(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    provider = ScriptedProvider(
        [
            Turn(text="", reasoning="r" * 50, finish_reason="length"),
            Turn(text="", reasoning="r" * 50, finish_reason="length"),
            Turn(text="done"),
        ]
    )
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    events = run(session, "continue")
    assert finish(events).status == "completed"
    assert len(provider.requests) == 3  # two summary tries, then the task: no third try
    assert any(m.meta.get("kind") == "compaction" for m in session.messages)
    assert session.messages[0].content == "original"


def test_a_checkpoint_after_an_overflow_is_asked_for_from_a_user_message(tmp_path):
    """Claude and Gemini refuse a conversation whose first message is a reply."""
    calls = [ToolCall(id="c", name="read", arguments="{}")]
    history = [Message("user", "task")]
    for _ in range(12):
        history += [
            Message("assistant", "x" * 4000, tool_calls=calls),
            Message("tool", "ok", tool_call_id="c", name="read"),
        ]
    overflow = ProviderError("context_window", "too long", status=400)
    provider = ScriptedProvider([Turn(error=overflow), Turn(text="checkpoint"), Turn(text="done")])
    session = Session(config(tmp_path), provider, messages=history)
    assert finish(run(session, "go on")).status == "completed"
    asked = provider.requests[1].messages
    assert COMPACTION_INSTRUCTION in asked[-1].content
    assert len(asked) < len(history)
    assert asked[0].role == "user"
    assert not any("left out" in m.content for m in session.messages)


def test_no_second_try_for_a_checkpoint_after_the_budget(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    costly = Usage(input_tokens=1_000_000)
    provider = ScriptedProvider([Turn(text="cut", finish_reason="length", usage=costly)] * 3)
    session = Session(
        config(tmp_path, compact_at_tokens=100, max_cost_usd=0.5, price=Price(1.0, 1.0, 1.0)),
        provider,
        messages=messages,
    )
    assert finish(run(session, "continue")).status == "limit"
    assert len(provider.requests) == 1


def test_a_cost_limit_reached_by_the_checkpoint_ends_the_run(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    costly = Usage(input_tokens=1_000_000)
    provider = ScriptedProvider([Turn(text="checkpoint", usage=costly), Turn(text="done")])
    session = Session(
        config(tmp_path, compact_at_tokens=100, max_cost_usd=0.5, price=Price(1.0, 1.0, 1.0)),
        provider,
        messages=messages,
    )
    assert finish(run(session, "continue")).status == "limit"
    assert len(provider.requests) == 1


def test_a_checkpoint_refused_for_its_pictures_is_asked_without_them(tmp_path):
    picture = tmp_path / "p.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 50)
    shown = [{"path": str(picture), "media_type": "image/png"}]
    messages = [Message("user", "original"), Message("user", "look", images=shown)]
    messages += [Message("assistant", "x" * 400) for _ in range(9)]
    refused = ProviderError("bad_request", "this model does not support image input", status=400)
    provider = ScriptedProvider([Turn(error=refused), Turn(text="checkpoint"), Turn(text="done")])
    session = Session(config(tmp_path, compact_at_tokens=100), provider, messages=messages)
    assert finish(run(session, "continue")).status == "completed"
    assert not any(m.images for m in provider.requests[1].messages)
