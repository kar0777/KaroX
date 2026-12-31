"""Where hooks come from, and hooks that fail or hang."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from tests.hooks_kit import PY, hooks_file, make_session, one, run, script, tool_results
from tests.scripted import ScriptedProvider, Turn

from karox6 import hooks as hooks_mod
from karox6.core import events as ev
from karox6.core.config import SessionConfig
from karox6.core.session import Session
from karox6.tools.shell import ShellInfo


def test_a_failing_or_slow_hook_only_warns(tmp_path):
    broken = script(tmp_path / "s", "broken.py", "sys.exit(3)\n")
    slow = script(tmp_path / "s", "slow.py", "import time; time.sleep(30)\n")
    hooks_file(tmp_path / "home", {"PreToolUse": one(broken) + one(slow, timeout=1)})
    session, provider = make_session(
        tmp_path, [Turn(calls=[("bash", {"command": "echo hi"})]), Turn(text="ok")]
    )
    events = run(session, "go")
    texts = [e.text for e in events if isinstance(e, ev.Notice) and e.kind == "hook"]
    assert any("failed (exit 3)" in t for t in texts)
    assert any("longer than 1s" in t for t in texts)
    assert "hi" in tool_results(provider)[0]  # the call still ran


def test_plugin_hooks_get_their_root_and_bad_files_warn(tmp_path):
    home = tmp_path / "my home"  # a space: the shell expands the quoted variable
    plugin = home / "plugins" / "guard"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "guard"}')
    (plugin / "hooks").mkdir()
    (plugin / "check.py").write_text(
        "import json, os\n"
        "print(json.dumps({'hookSpecificOutput': {'additionalContext':"
        " 'root ok: ' + str(os.path.isfile(os.path.join(os.environ['CLAUDE_PLUGIN_ROOT'],"
        " 'check.py')))}}))\n"
    )
    command = f'"{PY}" "${{CLAUDE_PLUGIN_ROOT}}/check.py"'
    (plugin / "hooks" / "hooks.json").write_text(
        json.dumps({"hooks": {"PostToolUse": one(command)}})
    )
    hooks_file(home, {"Notification": one("echo hi")})
    warn: list[str] = []
    found = hooks_mod.load(home, warn)
    assert [h.command for h in found] == [command]  # never pasted into the command text
    assert found[0].source == "plugin:guard"
    assert any("Notification hooks are not supported" in w for w in warn)
    ws = tmp_path / "ws"
    ws.mkdir()
    provider = ScriptedProvider([Turn(calls=[("bash", {"command": "echo hi"})]), Turn(text="ok")])
    session = Session(SessionConfig(model="m", workspace=ws, home=home, hooks=True), provider)
    events = run(session, "go")
    assert "[hook] root ok: True" in tool_results(provider)[0]
    notices = [e.text for e in events if isinstance(e, ev.Notice) and e.kind == "hook"]
    assert any("Notification hooks are not supported" in t for t in notices)
    (home / "hooks.json").write_text("{not json")
    warn = []
    hooks_mod.load(home, warn)
    assert any("not JSON" in w for w in warn)


def test_problems_are_shown_even_when_no_hook_loads(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "hooks.json").write_text("{not json")
    session, _ = make_session(tmp_path, [Turn(text="ok")])
    assert session.hooks is None
    events = run(session, "hi")
    assert any(isinstance(e, ev.Notice) and "not JSON" in e.text for e in events)


def test_project_dir_is_known_to_powershell_hooks(tmp_path):
    shell = ShellInfo("pwsh", "pwsh", "pwsh")
    hooks = hooks_mod.Hooks([], session_id="s", workspace=tmp_path, shell=shell)
    hook = hooks_mod.Hook("Stop", "", 'python "${KAROX_PROJECT_DIR}/check.py"', 5.0, "user")
    assert hooks._command(hook) == 'python "${env:KAROX_PROJECT_DIR}/check.py"'


def test_matchers_know_claude_code_names():
    assert hooks_mod._matches("Bash", "bash")
    assert hooks_mod._matches("Write|Edit", "apply_patch")
    assert hooks_mod._matches("mcp__calc__.*", "mcp__calc__add")
    assert not hooks_mod._matches("Read", "bash")
    assert hooks_mod._matches("*", "anything")
    assert hooks_mod._matches("(", "(")  # a broken regex compares as text


def test_hooks_are_off_unless_asked(tmp_path, monkeypatch):
    hooks_file(tmp_path / "home", {"Stop": one("exit 2")})
    ws = tmp_path / "ws"
    ws.mkdir()
    off = Session(
        SessionConfig(model="m", workspace=ws, home=tmp_path / "home"),
        ScriptedProvider([Turn(text="ok")]),
    )
    assert off.hooks is None
    monkeypatch.setenv("KAROX_HOOKS", "0")
    assert not hooks_mod.enabled(True)
    monkeypatch.delenv("KAROX_HOOKS")
    assert hooks_mod.enabled(None)
    assert not hooks_mod.enabled(False)


def test_a_timeout_kills_what_the_hook_started(tmp_path):
    import time

    child = script(
        tmp_path / "s",
        "parent.py",
        "import subprocess\n"
        "subprocess.run([sys.executable, '-c', 'import time; time.sleep(60)'])\n",
    )
    hooks_file(tmp_path / "home", {"PreToolUse": one(child, timeout=1)})
    session, _ = make_session(
        tmp_path, [Turn(calls=[("bash", {"command": "echo hi"})]), Turn(text="ok")]
    )
    began = time.monotonic()
    events = run(session, "go")
    assert time.monotonic() - began < 30  # the grandchild holding the pipes is gone too
    assert any(isinstance(e, ev.Notice) and "longer than 1s" in e.text for e in events)


def test_a_hook_that_leaves_a_process_running_is_not_waited_for(tmp_path):
    import time

    pid_file = tmp_path / "pid.txt"
    hook = script(
        tmp_path / "s",
        "daemon.py",
        "import subprocess\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],"
        " stdout=sys.stdout, stderr=sys.stderr)\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "print('server started')\n",
    )
    hooks_file(tmp_path / "home", {"UserPromptSubmit": one(hook, timeout=20)})
    session, provider = make_session(tmp_path, [Turn(text="ok")])
    began = time.monotonic()
    try:
        events = run(session, "go")
        assert time.monotonic() - began < 12  # not the 20 s timeout, not the child's 30 s
        assert "server started" in provider.requests[0].messages[-1].content
        assert not any(isinstance(e, ev.Notice) and "longer than" in e.text for e in events)
    finally:
        if pid_file.exists():
            from karox6.tools.proc import kill_tree

            kill_tree(int(pid_file.read_text()))


@pytest.mark.parametrize(
    "groups",
    [
        "5",
        '[{"hooks": 5}]',
        '[{"hooks": "exit 1"}]',
        "[[]]",
        '[{"hooks": ["exit 1"]}]',
        '[{"hooks": [{"type": "prompt", "command": "exit 1"}]}]',
    ],
)
def test_a_hooks_file_of_another_shape_adds_nothing(tmp_path, groups):
    (tmp_path / "hooks.json").write_text('{"hooks": {"Stop": ' + groups + "}}")
    assert hooks_mod.load(tmp_path, []) == []


def test_hooks_hold_for_subagents(tmp_path):
    home = tmp_path / "home"
    hooks_file(home, {"PreToolUse": one(script(home, "no.py", "sys.exit(2)\n"), "Read")})
    session, provider = make_session(tmp_path, [])
    turns = [
        Turn(calls=[("agent", {"description": "d", "prompt": "p"})]),
        Turn(calls=[("read", {"file_path": "a.py"})]),
        Turn(text="report"),
        Turn(text="done"),
    ]
    config = replace(session.config, subagents=True)
    provider = ScriptedProvider(turns)
    run(Session(config, provider), "go")
    child = [m.content for m in provider.requests[2].messages if m.role == "tool"]
    assert "blocked this call" in child[0]


def test_questions_of_one_run_are_numbered_through(tmp_path):
    home = tmp_path / "home"
    ask = "print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'ask'}}))\n"
    hooks_file(home, {"PreToolUse": one(script(home, "ask.py", ask))})
    calls = [("read", {"file_path": "a.py"}), ("read", {"file_path": "b.py"})]
    session, _ = make_session(tmp_path, [Turn(calls=calls), Turn(text="ok")] * 2)

    async def yes(_request):
        return True

    session.approver = yes
    for _ in range(2):
        events = run(session, "go")
        asked = [e.request_id for e in events if isinstance(e, ev.ApprovalRequested)]
        assert asked == ["approval-1", "approval-2"], [e for e in events if e.type == "notice"]
