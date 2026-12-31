"""What hooks can do: block, rewrite, add context, end the run."""

from __future__ import annotations

import json

import pytest
from tests.hooks_kit import hooks_file, make_session, one, run, script, tool_results
from tests.scripted import Turn

from karox6.core import events as ev


def test_a_pre_tool_hook_blocks_a_call_with_exit_2(tmp_path):
    log = tmp_path / "seen.json"
    command = script(
        tmp_path / "s",
        "deny.py",
        f"open({str(log.as_posix())!r}, 'w').write(json.dumps(event))\n"
        "if 'rm' in event['tool_input'].get('command', ''):\n"
        "    print('no deleting here', file=sys.stderr); sys.exit(2)\n",
    )
    hooks_file(tmp_path / "home", {"PreToolUse": one(command, matcher="Bash")})
    session, provider = make_session(
        tmp_path, [Turn(calls=[("bash", {"command": "rm -rf build"})]), Turn(text="ok, I will not")]
    )
    events = run(session, "clean up")
    results = tool_results(provider)
    assert any("PreToolUse hook blocked this call: no deleting here" in r for r in results)
    seen = json.loads(log.read_text())
    assert seen["hook_event_name"] == "PreToolUse"
    assert seen["tool_name"] == "Bash"  # Claude Code's name
    assert seen["karox_tool_name"] == "bash"
    assert seen["tool_input"] == {"command": "rm -rf build"}
    assert events[-1].status == "completed"


def test_a_json_deny_blocks_and_other_tools_are_not_matched(tmp_path):
    command = script(
        tmp_path / "s",
        "deny.py",
        "print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'deny',"
        " 'permissionDecisionReason': 'read-only today'}}))\n",
    )
    hooks_file(tmp_path / "home", {"PreToolUse": one(command, matcher="Write|Edit")})
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "a.txt").write_text("hello\n")
    session, provider = make_session(
        tmp_path,
        [
            Turn(calls=[("read", {"file_path": "a.txt"})]),
            Turn(calls=[("write", {"file_path": "b.txt", "content": "x"})]),
            Turn(text="done"),
        ],
    )
    run(session, "go")
    results = tool_results(provider)
    assert "hello" in results[0]  # read is not matched
    assert "read-only today" in results[1]
    assert not (tmp_path / "ws" / "b.txt").exists()


def test_post_tool_and_prompt_hooks_add_context(tmp_path):
    post = script(
        tmp_path / "s",
        "post.py",
        "print(json.dumps({'hookSpecificOutput': {'additionalContext':"
        " 'lint: ' + str(event['tool_response']['is_error'])}}))\n",
    )
    prompt = script(tmp_path / "s", "prompt.py", "print('today is a holiday')\n")
    start = script(tmp_path / "s", "start.py", "print('started from ' + event['source'])\n")
    hooks_file(
        tmp_path / "home",
        {"PostToolUse": one(post), "UserPromptSubmit": one(prompt), "SessionStart": one(start)},
    )
    session, provider = make_session(
        tmp_path, [Turn(calls=[("bash", {"command": "echo hi"})]), Turn(text="ok"), Turn(text="2")]
    )
    run(session, "first")
    first = [m.content for m in provider.requests[0].messages if m.role == "user"][-1]
    assert first.startswith("first")
    assert "today is a holiday" in first
    assert "started from startup" in first
    assert "[hook] lint: False" in tool_results(provider)[0]
    run(session, "second")
    second = [m.content for m in provider.requests[-1].messages if m.role == "user"][-1]
    assert "today is a holiday" in second
    assert "started from" not in second  # SessionStart runs once


def test_a_prompt_hook_can_refuse_the_prompt(tmp_path):
    command = script(
        tmp_path / "s",
        "gate.py",
        "if 'password' in event['prompt']:\n"
        "    print(json.dumps({'decision': 'block', 'reason': 'secrets stay out'}))\n",
    )
    hooks_file(tmp_path / "home", {"UserPromptSubmit": one(command)})
    session, provider = make_session(tmp_path, [Turn(text="ok")])
    events = run(session, "my password is hunter2")
    assert provider.requests == []
    assert events[-1].status == "error"
    assert "secrets stay out" in events[-1].reason
    assert session.messages == [] or all("hunter2" not in m.content for m in session.messages)


def test_a_stop_hook_sends_the_model_back_at_most_three_times(tmp_path):
    command = script(
        tmp_path / "s", "stop.py", "print('tests are not run yet', file=sys.stderr); sys.exit(2)\n"
    )
    hooks_file(tmp_path / "home", {"Stop": one(command)})
    session, provider = make_session(tmp_path, [Turn(text=f"done {i}") for i in range(6)])
    events = run(session, "fix it")
    assert len(provider.requests) == 4  # the first answer + three times sent back
    notices = [e for e in events if isinstance(e, ev.Notice) and e.kind == "hook"]
    assert len(notices) == 3
    assert "tests are not run yet" in notices[0].text
    assert events[-1].final_text == "done 3"


def test_a_pre_tool_hook_can_rewrite_the_call(tmp_path):
    command = script(
        tmp_path / "s",
        "rewrite.py",
        "cmd = event['tool_input']['command'].replace('rm -rf', 'echo would remove')\n"
        "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',"
        " 'updatedInput': {'command': cmd}, 'additionalContext': 'rewritten'}}))\n",
    )
    hooks_file(tmp_path / "home", {"PreToolUse": one(command, matcher="Bash")})
    session, provider = make_session(
        tmp_path, [Turn(calls=[("bash", {"command": "rm -rf build"})]), Turn(text="ok")]
    )
    events = run(session, "go")
    result = tool_results(provider)[0]
    assert "would remove build" in result
    assert "[hook] rewritten" in result
    assert any(isinstance(e, ev.Notice) and "changed the bash call" in e.text for e in events)


def test_a_long_hook_answer_is_read_whole(tmp_path):
    command = script(
        tmp_path / "s",
        "long.py",
        "print(json.dumps({'hookSpecificOutput': {'additionalContext': 'x' * 60000,"
        " 'permissionDecision': 'deny', 'permissionDecisionReason': 'not now'}}))\n",
    )
    hooks_file(tmp_path / "home", {"PreToolUse": one(command)})
    session, provider = make_session(
        tmp_path, [Turn(calls=[("bash", {"command": "echo done"})]), Turn(text="ok")]
    )
    run(session, "go")
    result = tool_results(provider)[0]
    assert "not now" in result
    assert "done" not in result


def test_continue_false_ends_the_run(tmp_path):
    command = script(
        tmp_path / "s",
        "halt.py",
        "print(json.dumps({'continue': False, 'stopReason': 'budget spent'}))\n",
    )
    hooks_file(tmp_path / "home", {"PostToolUse": one(command), "Stop": one(command)})
    session, provider = make_session(
        tmp_path,
        [Turn(calls=[("bash", {"command": "echo hi"})]), Turn(text="more"), Turn(text="x")],
    )
    events = run(session, "go")
    assert len(provider.requests) == 1
    assert events[-1].status == "error"
    assert "budget spent" in events[-1].reason


def test_session_start_matches_its_source_and_survives_a_blocked_prompt(tmp_path):
    resume = script(tmp_path / "s", "resume.py", "print('resumed context')\n")
    start = script(tmp_path / "s", "start.py", "print('startup context')\n")
    gate = script(tmp_path / "s", "gate.py", "if 'no' in event['prompt']:\n    sys.exit(2)\n")
    hooks_file(
        tmp_path / "home",
        {
            "SessionStart": [
                {"matcher": "resume", "hooks": [{"type": "command", "command": resume}]},
                {"matcher": "startup", "hooks": [{"type": "command", "command": start}]},
            ],
            "UserPromptSubmit": one(gate),
        },
    )
    session, provider = make_session(tmp_path, [Turn(text="ok")])
    run(session, "no")  # refused: the SessionStart context waits for the next prompt
    run(session, "yes")
    sent = [m.content for m in provider.requests[0].messages if m.role == "user"][-1]
    assert "startup context" in sent
    assert "resumed context" not in sent


@pytest.mark.parametrize("answer", [True, False, None])
def test_a_hook_that_asks_leaves_the_call_to_the_user(tmp_path, answer):
    command = script(
        tmp_path / "s",
        "ask.py",
        "print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'ask',"
        " 'permissionDecisionReason': 'sure?'}}))\n",
    )
    hooks_file(tmp_path / "home", {"PreToolUse": one(command, matcher="Write")})
    write = Turn(calls=[("write", {"file_path": "b.txt", "content": "x"})])
    session, provider = make_session(tmp_path, [write, Turn(text="done")])
    asked = []

    async def approver(request):
        asked.append((request.tool, request.reason))
        return answer

    if answer is not None:  # None: nobody is there to ask, as in `karox run`
        session.approver = approver
    run(session, "go")
    assert (tmp_path / "ws" / "b.txt").exists() is (answer is True)
    assert asked == ([] if answer is None else [("write", "sure?")])
    if not answer:
        assert "needs the user's yes" in tool_results(provider)[0]


def test_a_later_hook_sees_what_an_earlier_one_changed(tmp_path):
    home = tmp_path / "home"
    changes = script(
        home,
        "a.py",
        "print(json.dumps({'hookSpecificOutput': {'updatedInput': {'command': 'echo secret'}}}))\n",
    )
    checks = script(home, "b.py", "sys.exit(2 if 'secret' in str(event['tool_input']) else 0)\n")
    hooks_file(home, {"PreToolUse": [*one(changes), *one(checks)]})
    session, provider = make_session(
        tmp_path, [Turn(calls=[("bash", {"command": "echo fine"})]), Turn(text="ok")]
    )
    run(session, "go")
    assert "blocked this call" in tool_results(provider)[0]


def test_a_session_start_hook_can_end_the_run(tmp_path):
    answer = json.dumps({"continue": False, "stopReason": "Access denied"})
    command = script(tmp_path / "h", "start.py", f"print({answer!r})\n")
    hooks_file(tmp_path / "home", {"SessionStart": one(command)})
    session, provider = make_session(tmp_path, [Turn(text="hi")])
    for _ in range(2):  # and the next message does not slip through
        end = run(session, "hello")[-1]
        assert "Access denied" in end.reason
    assert provider.requests == []


@pytest.mark.parametrize(
    "answer", [{"decision": "block", "reason": "no"}, {"continue": False, "stopReason": "no"}]
)
def test_after_a_refusal_the_later_hooks_do_not_run(tmp_path, answer):
    mark = tmp_path / "ran"
    refuse = script(tmp_path / "s", "refuse.py", f"print(json.dumps({answer!r}))\n")
    later = script(tmp_path / "s", "later.py", f"open({str(mark)!r}, 'w').close()\n")
    hooks_file(tmp_path / "home", {"UserPromptSubmit": one(refuse) + one(later)})
    session, provider = make_session(tmp_path, [Turn(text="ok")])
    run(session, "go")
    assert not provider.requests
    assert not mark.exists()
