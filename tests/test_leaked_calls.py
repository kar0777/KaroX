import json

from tests.openai_chat_kit import chunk, run_response, sse

from karox6.core.messages import Message
from karox6.providers.base import ModelRequest, ToolSpec
from karox6.providers.leaked_calls import recover_leaked_calls

B = "｜"
TOOLS = ("bash", "read", "edit")

# The reply ReformBoss returned as plain content on 2026-12-10 (the first invoke lost
# its closing tags on the way).
REFORMBOSS = (
    "I'll start by exploring the repository structure and understanding the codebase.\n\n"
    f"<{B}DSML{B} calls>\n"
    f'<{B}DSML{B} invoke name="bash">\n'
    f'<{B}DSML{B} parameter name="command" string="true">cd /app && git status && ls\n'
    f'<{B}DSML{B} parameter name="description" string="true">Check git status\n\n'
    f'<{B}DSML{B} invoke name="bash">\n'
    f'<{B}DSML{B} parameter name="command" string="true">cd /app && ls tests | head -50'
    f"</{B}DSML{B} parameter>\n"
    f'<{B}DSML{B} parameter name="description" string="true">List tests</{B}DSML{B} parameter>\n'
    f"</{B}DSML{B} invoke>\n"
    f"</{B}DSML{B} calls>"
)


def args(call):
    return json.loads(call.arguments)


def test_dsml_left_in_the_text_becomes_calls():
    text, calls = recover_leaked_calls(REFORMBOSS, TOOLS)
    assert (
        text == "I'll start by exploring the repository structure and understanding the codebase."
    )
    assert [c.name for c in calls] == ["bash", "bash"]
    assert args(calls[0]) == {
        "command": "cd /app && git status && ls",
        "description": "Check git status",
    }
    assert args(calls[1]) == {
        "command": "cd /app && ls tests | head -50",
        "description": "List tests",
    }
    assert len({c.id for c in calls}) == 2


def test_dsml_non_string_parameters_are_json():
    text = (
        f'<{B}DSML{B}function_calls>\n<{B}DSML{B}invoke name="read">\n'
        f'<{B}DSML{B}parameter name="file_path" string="true">a.py</{B}DSML{B}parameter>\n'
        f'<{B}DSML{B}parameter name="offset" string="false">10</{B}DSML{B}parameter>\n'
        f"</{B}DSML{B}invoke>\n</{B}DSML{B}function_calls>"
    )
    _, calls = recover_leaked_calls(text, TOOLS)
    assert args(calls[0]) == {"file_path": "a.py", "offset": 10}


def test_deepseek_tool_tokens():
    v3 = (
        "Reading.<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>read\n"
        '```json\n{"file_path": "a.py"}\n```<｜tool▁call▁end｜><｜tool▁calls▁end｜>'
    )
    text, calls = recover_leaked_calls(v3, TOOLS)
    assert text == "Reading."
    assert (calls[0].name, args(calls[0])) == ("read", {"file_path": "a.py"})
    v31 = '<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>bash<｜tool▁sep｜>{"command": "ls"}<｜tool▁call▁end｜>'  # noqa: E501
    _, calls = recover_leaked_calls(v31, TOOLS)
    assert (calls[0].name, args(calls[0])) == ("bash", {"command": "ls"})


def test_hermes_and_glm_tool_call_tags():
    hermes = 'Ok.\n<tool_call>\n{"name": "bash", "arguments": {"command": "ls"}}\n</tool_call>'
    text, calls = recover_leaked_calls(hermes, TOOLS)
    assert text == "Ok."
    assert args(calls[0]) == {"command": "ls"}
    glm = (
        "<tool_call>read\n<arg_key>file_path</arg_key>\n<arg_value>a.py</arg_value>\n"
        "<arg_key>limit</arg_key>\n<arg_value>20</arg_value>\n</tool_call>"
    )
    _, calls = recover_leaked_calls(glm, TOOLS)
    assert (calls[0].name, args(calls[0])) == ("read", {"file_path": "a.py", "limit": 20})


def test_plain_text_and_unknown_tools_stay_text():
    assert recover_leaked_calls("All done: the tests pass.", TOOLS) is None
    assert recover_leaked_calls("Use <tool_call> tags to call tools.", TOOLS) is None
    unknown = '<tool_call>{"name": "launch_rocket", "arguments": {}}</tool_call>'
    assert recover_leaked_calls(unknown, TOOLS) is None
    assert recover_leaked_calls(REFORMBOSS, ()) is None


def _req(tools):
    return ModelRequest(
        "model",
        "system",
        [Message("user", "hi")],
        tools=[ToolSpec(t, t, {"type": "object"}) for t in tools],
    )


def test_provider_turns_leaked_markup_into_tool_calls():
    body = sse(chunk({"content": REFORMBOSS}, "stop"))
    result, _ = run_response(body, req=_req(TOOLS))
    assert result.finish_reason == "tool_calls"
    assert [c.name for c in result.message.tool_calls] == ["bash", "bash"]
    assert not result.message.content.count("DSML")


def test_provider_keeps_text_without_tools_or_when_cut():
    result, _ = run_response(sse(chunk({"content": REFORMBOSS}, "stop")), req=_req(()))
    assert result.finish_reason == "stop"
    assert not result.message.tool_calls
    result, _ = run_response(sse(chunk({"content": REFORMBOSS}, "length")), req=_req(TOOLS))
    assert result.finish_reason == "length"
    assert not result.message.tool_calls


def test_calls_of_two_turns_have_different_ids():
    text = '<tool_call>{"name": "read", "arguments": {}}</tool_call>'
    first, second = (recover_leaked_calls(text, ["read"])[1][0].id for _ in range(2))
    assert first != second


def test_an_example_in_code_is_no_call():
    call = '<tool_call>{"name":"write","arguments":{"file_path":"a","content":"b"}}</tool_call>'
    for text in (f"So:\n```xml\n{call}\n```\nThat is it.", f"Write `{call}` there."):
        assert recover_leaked_calls(text, ["write"]) is None
    assert recover_leaked_calls(f"```\nx\n```\n{call}", ["write"]) is not None
    unknown = call.replace("write", "other")
    assert recover_leaked_calls(f"{unknown}\n```\n{call}\n```", ["write"]) is None
    tick = call.replace('"b"', '"`b"')  # a backtick in one call says nothing about the next
    _, calls = recover_leaked_calls(tick + call, ["write"])
    assert len(calls) == 2


def test_a_dsml_example_after_a_call_is_no_call():
    def call(name):
        path = (
            f'<{B}DSML{B} parameter name="file_path" string="true">`{name}</{B}DSML{B} parameter>'
        )
        return f'<{B}DSML{B} invoke name="read">\n{path}\n</{B}DSML{B} invoke>'

    _, calls = recover_leaked_calls(f"{call('a')}\nSo:\n```\n{call('b')}\n```\n{call('c')}", TOOLS)
    assert [args(c)["file_path"] for c in calls] == ["`a", "`c"]


def test_parameters_after_the_end_of_a_call_are_not_its_own():
    def param(value):
        return f'<{B}DSML{B} parameter name="command">{value}</{B}DSML{B} parameter>'

    call = f'<{B}DSML{B} invoke name="bash">\n{param("ls")}\n</{B}DSML{B} invoke>'
    _, calls = recover_leaked_calls(f"{call}\nLike this:\n```\n{param('rm x')}\n```", TOOLS)
    assert [args(c) for c in calls] == [{"command": "ls"}]
