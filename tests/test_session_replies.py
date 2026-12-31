"""Replies that are cut, empty, refused or broken."""

from __future__ import annotations

import pytest
from tests.scripted import ScriptedProvider, Turn
from tests.session_kit import config, finish, results, run

from karox6.core.events import RunFinished
from karox6.core.messages import Message, Price, ToolCall, Usage
from karox6.core.session import Session
from karox6.providers.base import ProviderError
from karox6.providers.retry import RetryPolicy


@pytest.mark.parametrize(("count", "status"), [(1, "completed"), (4, "error")])
def test_truncation(tmp_path, count, status):
    provider = ScriptedProvider(
        [Turn(text="partial", finish_reason="length") for _ in range(count)] + [Turn(text="done")]
    )
    events = run(Session(config(tmp_path), provider))
    assert finish(events).status == status
    assert len([e for e in events if e.type == "notice" and e.kind == "truncated"]) == min(count, 3)


def test_an_all_thinking_cut_eases_effort_in_the_models_native_levels(tmp_path):
    provider = ScriptedProvider(
        [Turn(text="", reasoning="still thinking", finish_reason="length"), Turn(text="done")]
    )
    cfg = config(tmp_path, reasoning_effort="high")
    cfg.model = "deepseek-chat"
    events = run(Session(cfg, provider))
    assert finish(events).status == "completed"
    assert [r.reasoning_effort for r in provider.requests] == ["high", "low"]
    assert [r.effort_is_canonical for r in provider.requests] == [True, True]
    assert any(
        e.type == "notice" and e.kind == "effort" and "reasoning effort low" in e.text
        for e in events
    )


@pytest.mark.parametrize(
    ("code", "status", "event"), [("rate_limit", "completed", "retry"), ("auth", "error", "error")]
)
def test_provider_errors(tmp_path, code, status, event):
    provider = ScriptedProvider([Turn(error=ProviderError(code, "failed")), Turn(text="done")])
    events = run(Session(config(tmp_path, retry=RetryPolicy(initial_delay_s=0.001)), provider))
    assert finish(events).status == status
    assert any(e.type == event for e in events)


def test_empty_reply_is_answered_with_a_notice_not_a_resend(tmp_path):
    empty = ProviderError("empty_response", "the model returned no text and no tool calls")
    provider = ScriptedProvider([Turn(error=empty), Turn(text="done")])
    session = Session(config(tmp_path, retry=RetryPolicy(max_retries=0)), provider)
    events = run(session)
    assert finish(events).status == "completed"
    # the request after the empty reply differs from the one before it
    assert provider.requests[1].messages[-1].content.startswith("Your previous reply was empty")
    assert len(provider.requests[1].messages) == len(provider.requests[0].messages) + 1


def test_empty_replies_end_the_run_after_the_cap(tmp_path):
    empty = ProviderError("empty_response", "the model returned no text and no tool calls")
    provider = ScriptedProvider([Turn(error=empty) for _ in range(5)])
    events = run(Session(config(tmp_path, retry=RetryPolicy(max_retries=0)), provider))
    assert finish(events).status == "error"
    assert len(provider.requests) == 4  # the first reply and three notices


def test_truncation_limit_counts_consecutive_replies(tmp_path):
    cut = Turn(text="partial", finish_reason="length")
    ok = Turn(calls=[("glob", {"pattern": "*.none"})])
    provider = ScriptedProvider([cut, cut, ok, cut, cut, ok, Turn(text="done")])
    events = run(Session(config(tmp_path), provider))
    finished = next(e for e in events if isinstance(e, RunFinished))
    assert finished.status == "completed"
    assert finished.final_text == "done"


def test_content_filter_stop_is_not_a_completed_run(tmp_path):
    provider = ScriptedProvider([Turn(text="I will now", finish_reason="content_filter")])
    events = run(Session(config(tmp_path), provider))
    assert finish(events).status == "error"


def test_an_empty_reply_to_the_checkpoint_request_does_not_end_the_run(tmp_path):
    """evo3, d6_w1: two of eight runs stopped at 200k tokens, one on code that did not build."""

    def empty():
        return Turn(error=ProviderError("empty_response", "the model returned nothing"))

    def session_with(turns):
        messages = [Message("user", "original")]
        messages += [Message("assistant", "x" * 400) for _ in range(9)]
        settings = config(tmp_path, compact_at_tokens=100, retry=RetryPolicy(max_retries=0))
        return Session(settings, ScriptedProvider(turns), messages=messages)

    second_try = session_with([empty(), Turn(text="checkpoint"), Turn(text="done")])
    assert finish(run(second_try, "continue")).status == "completed"
    assert second_try.provider.requests[1].tools == []
    assert any("checkpoint" in m.content for m in second_try.messages)
    never = session_with([empty(), empty(), Turn(text="done")])
    assert finish(run(never, "continue")).status == "completed"
    assert never.messages[0].content == "original"
    assert any(m.meta.get("kind") == "compaction" for m in never.messages)


def test_an_empty_refused_reply_ends_the_run_and_is_not_kept(tmp_path):
    session = Session(
        config(tmp_path), ScriptedProvider([Turn(text="", finish_reason="content_filter")])
    )
    done = finish(run(session))
    assert done.status == "error"
    assert "content_filter" in done.reason
    assert not [m for m in session.messages if m.role == "assistant"]


class _WithStandIn(ScriptedProvider):
    """Has a second model for what the first one declines, and none for the second."""

    @staticmethod
    def stand_in(model):
        return {"claude-sonnet-5-6": "claude-sonnet-5-5"}.get(model)


def test_a_declined_request_goes_on_with_the_stand_in_model(tmp_path):
    """Sonnet 5.6 declined a harmless DNA task at the first request and the run ended."""
    declined = Turn(finish_reason="content_filter")
    provider = _WithStandIn([declined, Turn(calls=[("bash", {"command": "echo 1"})]), Turn("done")])
    session = Session(config(tmp_path), provider)
    session.config.model = "claude-sonnet-5-6"
    events = run(session)
    assert finish(events).status == "completed"
    assert finish(events).final_text == "done"
    asked = [(r.model, r.reasoning_effort) for r in provider.requests]
    # stays there, at the effort the first model would have used (its own default is high)
    assert asked == [("claude-sonnet-5-6", None)] + [("claude-sonnet-5-5", "medium")] * 2
    said = [e.text for e in events if e.type == "notice" and e.kind == "stand_in"]
    assert len(said) == 1
    assert "claude-sonnet-5-5" in said[0]
    # the declined reply is not kept: an empty turn would be refused by the API
    assert [m.role for m in session.messages] == ["user", "assistant", "tool", "assistant"]
    session.config.model = "another"  # /model: the user's choice counts again
    assert session.requests.build().model == "another"


def test_a_request_every_model_declines_ends_the_run(tmp_path):
    provider = _WithStandIn([Turn(finish_reason="content_filter")] * 5)
    session = Session(config(tmp_path), provider)
    session.config.model = "claude-sonnet-5-6"
    events = run(session)
    assert finish(events).status == "error"
    assert "content_filter" in finish(events).reason
    assert len(provider.requests) == 2


def test_calls_of_a_filtered_reply_are_not_run(tmp_path):
    turn = Turn(
        calls=[("write", {"file_path": "a", "content": "b"})], finish_reason="content_filter"
    )
    session = Session(config(tmp_path), ScriptedProvider([turn]))
    assert finish(run(session)).status == "error"
    assert not (tmp_path / "a").exists()
    assert len(results(session)) == 1  # the call has its answer: the chat can go on


def test_an_empty_reply_is_counted(tmp_path):
    class Empty:
        name = "empty"

        async def complete(self, request, on_delta=None):
            raise ProviderError("empty_response", "nothing", usage=Usage(10, output_tokens=20))

    cfg = config(tmp_path, retry=RetryPolicy(max_retries=1))
    session = Session(cfg, Empty())
    run(session)
    assert session.usage.requests >= 2
    assert session.usage.output_tokens == 20 * session.usage.requests


def test_an_id_used_twice_gets_both_results(tmp_path):
    session = Session(config(tmp_path), ScriptedProvider([]))
    calls = [ToolCall(id="c", name="bash", arguments="{}") for _ in range(2)]
    session.append(Message("assistant", "", tool_calls=calls))
    session.append(Message("tool", "ran", tool_call_id="c", name="bash"))
    session._close_dangling_calls()
    session._close_dangling_calls()
    assert len(results(session)) == 2


def test_a_repeated_reply_of_several_calls_is_stopped(tmp_path):
    both = [("read", {"file_path": "a"}), ("read", {"file_path": "b"})]
    session = Session(
        config(tmp_path, loop_hard_stop=4), ScriptedProvider([Turn(calls=both) for _ in range(9)])
    )
    events = run(session)
    assert finish(events).status == "loop"
    assert finish(events).steps == 4
    # the same call twice, written with and without a space by turns
    turns = []
    for _ in range(9):
        turns.append(Turn(calls=[("read", '{"file_path":"a"}'), ("read", '{"file_path":"a"}')]))
        turns.append(Turn(calls=[("read", '{"file_path":"a"}'), ("read", '{"file_path": "a"}')]))
    session = Session(config(tmp_path, loop_hard_stop=4), ScriptedProvider(turns))
    assert finish(run(session)).status == "loop"


def test_an_empty_checkpoint_reply_is_counted(tmp_path):
    messages = [Message("user", "original")] + [Message("assistant", "x" * 400) for _ in range(9)]
    empty = ProviderError("empty_response", "nothing", usage=Usage(input_tokens=1_000_000))
    provider = ScriptedProvider([Turn(error=empty)] * 9)
    session = Session(
        config(
            tmp_path,
            compact_at_tokens=100,
            max_cost_usd=0.5,
            price=Price(1.0, 1.0, 1.0),
            retry=RetryPolicy(max_retries=0),
        ),
        provider,
        messages=messages,
    )
    assert finish(run(session, "continue")).status == "limit"
    assert len(provider.requests) == 1
