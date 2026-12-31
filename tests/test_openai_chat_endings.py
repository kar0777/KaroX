"""How a reply of the chat protocol ends, whole or broken."""

from __future__ import annotations

import json

import pytest
from tests.openai_chat_kit import chunk, request, run_response, sse, stream_then_reset

from karox6.providers.base import ModelRequest, ProviderError, ToolSpec


def test_reset_after_the_reply_finished_keeps_it():
    result, calls = stream_then_reset(sse(chunk({"content": "ok"}, "stop")))
    assert result.message.content == "ok"
    assert calls == 1
    usage = {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1}}
    no_done = "".join(
        "data: " + json.dumps(c) + "\n\n" for c in (chunk({"content": "ok"}, "stop"), usage)
    )
    result, _ = stream_then_reset(no_done)
    assert result.message.content == "ok"
    # Without usage the max_tokens check cannot run: retried, not kept.
    with pytest.raises(ProviderError):
        stream_then_reset("data: " + json.dumps(chunk({"content": "ok"}, "stop")) + "\n\n")


def test_what_the_server_says_about_the_end_is_kept_for_diagnosis():
    """ReformBoss ended a reply mid-word with finish_reason "stop": only its own fields
    on the last chunk could tell such a reply apart, and they were dropped."""
    last = chunk({"content": ""}, "stop")
    last["choices"][0]["response_error"] = {
        "format_error": None,
        "content_validation": ["valid_text_chunk"],
    }
    last["choices"][0]["matched_stop"] = 1
    result, _ = run_response(sse(chunk({"content": "Продукт рабо"}), last))
    assert result.finish_reason == "stop"
    # the stop token id comes with every normal end: not kept
    assert result.provider_notes == {
        "response_error": {"format_error": None, "content_validation": ["valid_text_chunk"]}
    }
    assert result.flagged == ""  # a good reply by the server's own check
    plain, _ = run_response(sse(chunk({"content": "hi"}, "stop")))
    assert plain.provider_notes == {}  # nothing extra: nothing kept


def test_a_reply_the_server_flags_as_broken_is_marked():
    last = chunk({"content": ""}, "stop")
    last["choices"][0]["response_error"] = {
        "format_error": "unterminated_text",
        "details": ["y" * 1000],  # a long detail must not hide the flag
    }
    last["choices"][0]["native_finish_reason"] = "x" * 2000
    last["choices"][0]["matched_stop"] = True  # not a token id: kept
    result, _ = run_response(sse(chunk({"content": "Продукт рабо"}), last))
    assert result.flagged == "unterminated_text"
    assert result.provider_notes["response_error"]["details"]["chars"] > 1000
    huge = result.provider_notes["native_finish_reason"]
    assert huge["chars"] == 2002  # marked, never a cut-off dict
    assert len(huge["clipped"]) == 600
    assert result.provider_notes["matched_stop"] is True


@pytest.mark.parametrize("odd", ["truncated", ["x"], {"format_error": 1}, {"format_error": {}}])
def test_an_odd_response_error_does_not_break_the_reply(odd):
    last = chunk({"content": ""}, "stop")
    last["choices"][0]["response_error"] = odd
    result, _ = run_response(sse(chunk({"content": "ok"}), last))
    assert result.message.content == "ok"
    assert result.flagged == ("1" if odd == {"format_error": 1} else "")


def test_the_raw_finish_reason_is_kept_when_it_was_renamed():
    result, _ = run_response(sse(chunk({"content": "done"}, "end_turn")))
    assert result.finish_reason == "stop"
    assert result.provider_notes == {"finish_reason": "end_turn"}


def test_a_reply_aborted_by_the_server_reports_what_it_added():
    last = chunk({"content": ""}, "abort")
    last["choices"][0]["response_error"] = {"format_error": "aborted", "log": "z" * 900}
    last["choices"][0]["native_finish_reason"] = "upstream_timeout"
    with pytest.raises(ProviderError) as exc:
        run_response(sse(chunk({"content": "half"}), last))
    assert "aborted" in str(exc.value)
    assert "upstream_timeout" in str(exc.value)  # a long field does not hide the next


def test_done_with_usage_but_no_finish_reason_is_kept():
    usage = {"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1}}
    result, _ = run_response(sse(chunk({"content": "whole answer"}), usage))
    assert result.message.content == "whole answer"


def test_done_without_a_finish_reason_is_not_an_answer():
    with pytest.raises(ProviderError) as exc:
        run_response(sse(chunk({"content": "I will now edit"})))
    assert exc.value.code == "transport"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        ({"code": "rate_limit_exceeded", "message": "slow down"}, "rate_limit"),
        ({"code": "context_length_exceeded", "message": "too long"}, "context_window"),
        ({"type": "server_error", "message": "boom"}, "server"),
    ],
)
def test_stream_error_with_a_string_code(error, code):
    with pytest.raises(ProviderError) as exc:
        run_response(sse({"error": error}))
    assert exc.value.code == code


def test_a_bare_string_error_in_the_stream_that_names_an_overflow():
    # Some routes send {"error": "<text>"} with no code or type (xAI through gRPC bridges).
    refusal = "This model's maximum prompt length is 256000 but the request contains 300000 tokens."
    with pytest.raises(ProviderError) as exc:
        run_response(sse({"error": refusal}))
    assert exc.value.code == "context_window"
    with pytest.raises(ProviderError) as exc:
        run_response(sse({"error": "upstream connect error or disconnect/reset before headers"}))
    assert exc.value.code == "server"


def test_reset_after_complete_tool_calls_keeps_them_without_usage():
    call = {"index": 0, "id": "c1", "function": {"name": "read", "arguments": '{"path": "a"}'}}
    result, calls = stream_then_reset(
        "data: " + json.dumps(chunk({"tool_calls": [call]}, "tool_calls")) + "\n\n"
    )
    assert calls == 1  # not paid for twice
    assert json.loads(result.message.tool_calls[0].arguments) == {"path": "a"}
    cut = {"index": 0, "id": "c1", "function": {"name": "read", "arguments": '{"path": "a'}}
    with pytest.raises(ProviderError):  # incomplete arguments: not a finished reply
        stream_then_reset(
            "data: " + json.dumps(chunk({"tool_calls": [cut]}, "tool_calls")) + "\n\n"
        )


def test_a_reply_the_server_aborted_is_not_a_final_answer():
    with pytest.raises(ProviderError) as exc:
        run_response(sse(chunk({"content": "Now I will fix the"}, "abort")))
    assert exc.value.code == "server"  # retried like any server error


@pytest.mark.parametrize("stream", [True, False])
def test_a_refusal_that_quotes_a_call_runs_nothing(stream):
    tool = ToolSpec("bash", "", {"type": "object", "properties": {}})
    said = 'I will not run <tool_call>{"name": "bash", "arguments": {}}</tool_call>'
    message = {"content": None, "refusal": said}
    body = {"choices": [{"message": message, "finish_reason": "stop"}]}
    given = sse(chunk(message, "stop")) if stream else json.dumps(body)
    request = ModelRequest(model="m", system="", messages=[], tools=[tool])
    response = run_response(given, stream=stream, req=request)[0]
    assert response.message.tool_calls == []
    assert response.message.content == said


def test_a_second_version_of_the_reply_is_left_out():
    def said(index, name):
        call = {"index": 0, "id": name, "function": {"name": name, "arguments": "{}"}}
        return {"choices": [{"index": index, "delta": {"content": name, "tool_calls": [call]}}]}

    body = sse(said(0, "one"), said(1, "two"), chunk({}, "tool_calls"))
    message = run_response(body)[0].message
    assert (message.content, [c.name for c in message.tool_calls]) == ("one", ["one"])


def test_a_filtered_reply_as_long_as_the_limit_is_still_filtered():
    req = request()
    req.max_output_tokens = 7
    usage = {"prompt_tokens": 5, "completion_tokens": 7}
    body = sse(chunk({"content": "x"}, "content_filter"), {"choices": [], "usage": usage})
    assert run_response(body, req=req)[0].finish_reason == "content_filter"
