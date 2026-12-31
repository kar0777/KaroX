"""Instruction files deeper in the tree, imports, and the user's own."""

import asyncio
import contextlib

import pytest
from tests.scripted import ScriptedProvider, Turn

from karox6.context.compaction import prune_tool_results
from karox6.core.config import SessionConfig
from karox6.core.messages import Message
from karox6.core.rules import nested_instructions, project_instructions, touched
from karox6.core.session import Session
from karox6.core.tool_calls import ToolCalls


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def nested(root, *paths, shown=()):
    return nested_instructions([root / p for p in paths], root, root, set(shown))


def test_a_folders_rules_come_with_the_first_touch_only(tmp_path):
    put(tmp_path / "AGENTS.md", "root rule")
    rule = put(tmp_path / "web" / "AGENTS.md", "web rule")
    put(tmp_path / "api" / "AGENTS.md", "api rule")
    text, files = nested(tmp_path, "web/src/deep/a.ts")
    assert "web rule" in text
    assert "api rule" not in text
    assert "root rule" not in text
    assert files == [str(rule)]
    assert nested(tmp_path, "web/b.ts", shown=files) == ("", [])


def test_rules_of_other_peoples_code_and_outside_are_not_taken(tmp_path):
    root = tmp_path / "repo"
    put(root / "node_modules" / "x" / "AGENTS.md", "foreign")
    put(tmp_path / "other" / "AGENTS.md", "outside")
    assert nested(root, "node_modules/x/a.js", "../other/a.py") == ("", [])


def test_every_folder_from_the_root_to_the_workspace_counts(tmp_path):
    put(tmp_path / "AGENTS.md", "root rule")
    put(tmp_path / "a" / "AGENTS.md", "middle rule")
    put(tmp_path / "a" / "b" / "AGENTS.md", "own rule")
    text = project_instructions(tmp_path / "a" / "b", tmp_path)
    assert text.index("root rule") < text.index("middle rule") < text.index("own rule")


def test_imports_of_a_claude_file_are_read_inside_the_project(tmp_path):
    root = tmp_path / "repo"
    put(tmp_path / "secret.md", "not for the model")
    put(root / "docs" / "style.md", "style rule\n@more.md")
    put(root / "docs" / "more.md", "more rule\n@style.md")
    put(root / "CLAUDE.md", "See @docs/style.md.\n`@docs/code.md`\n@../secret.md mail a@b.c")
    put(root / "docs" / "code.md", "only an example")
    text = project_instructions(root, root)
    assert text.count("style rule") == 1
    assert text.count("more rule") == 1
    assert "not for the model" not in text
    assert "only an example" not in text


def test_the_users_own_rules_come_first(tmp_path):
    put(tmp_path / "home" / "AGENTS.md", "my rule")
    put(tmp_path / "ws" / "AGENTS.md", "project rule")
    text = project_instructions(tmp_path / "ws", None, tmp_path / "home")
    assert text.index("my rule") < text.index("project rule")


@pytest.mark.parametrize(
    ("name", "args", "path"),
    [
        ("read", {"file_paths": ["web/a.ts", "x"]}, "web/a.ts"),
        ("edit", {"file_path": "web/a.ts"}, "web/a.ts"),
        ("bash", {"command": "sed -n 1,9p web/a.ts | head"}, "web/a.ts"),
        ("bash", {"command": "cd web && cat a.ts"}, "web/a.ts"),
        ("bash", {"command": "cat a.ts", "workdir": "web"}, "web/a.ts"),
        ("apply_patch", {"input": "*** Update File: web/a.ts\n@@"}, "web/a.ts"),
    ],
)
def test_the_paths_a_call_touches(name, args, path):
    assert path in [p.replace("\\", "/") for p in touched(name, args)]


def test_a_cut_result_gives_up_its_rules():
    messages = [Message("tool", "x" * 60_000, tool_call_id="a", meta={"rules": ["w/AGENTS.md"]})]
    prune_tool_results(messages, keep_last=0)
    assert "rules" not in messages[0].meta


def test_the_model_sees_a_folders_rules_once_and_again_after_they_were_lost(tmp_path):
    import asyncio

    put(tmp_path / "web" / "AGENTS.md", "web rule")
    put(tmp_path / "web" / "a.ts", "code")
    look = ("read", {"file_path": "web/a.ts"})
    provider = ScriptedProvider(
        [
            Turn(calls=[look, look]),
            Turn(calls=[look]),
            Turn(text="done"),
            Turn(calls=[look]),
            Turn(text="done"),
        ]
    )
    settings = SessionConfig(model="test", workspace=tmp_path, home=tmp_path / "home")
    session = Session(settings, provider)

    async def turn(prompt):
        return [event async for event in session.run(prompt)]

    asyncio.run(turn("one"))
    told = [m for m in session.messages if "web rule" in m.content]
    assert len(told) == 1
    assert told[0].role == "tool"
    assert "web rule" not in provider.requests[0].system
    session.messages = [m for m in session.messages if m.role != "tool" and not m.tool_calls]
    asyncio.run(turn("two"))
    assert sum("web rule" in m.content for m in session.messages) == 1


def test_a_link_to_a_private_file_is_no_rule(tmp_path):
    root = tmp_path / "repo"
    key = put(tmp_path / "id_rsa", "PRIVATE")
    shared = put(tmp_path / "team" / "AGENTS.md", "team rule")
    (root / "src").mkdir(parents=True)
    try:
        (root / "AGENTS.md").symlink_to(key)
        (root / "src" / "AGENTS.md").symlink_to(key)
        (root / "src" / "CLAUDE.md").symlink_to(shared)
    except OSError:
        pytest.skip("symlinks need privileges here")
    assert project_instructions(root, root) == ""
    text, _ = nested(root, "src/a.py")
    assert "team rule" in text
    assert "PRIVATE" not in text


def test_a_stop_while_rules_are_read_keeps_the_results(tmp_path, monkeypatch):
    async def stopped(*_args):
        raise asyncio.CancelledError

    monkeypatch.setattr(ToolCalls, "_add_rules", stopped)
    config = SessionConfig(model="m", workspace=tmp_path, home=tmp_path / "home")
    calls = [("write", {"file_path": "a.txt", "content": "x\n"})]
    session = Session(config, ScriptedProvider([Turn(calls=calls), Turn(text="ok")]))

    async def go():
        with contextlib.suppress(asyncio.CancelledError):
            async for _ in session.run("go"):
                pass

    asyncio.run(go())
    assert [m.content for m in session.messages if m.role == "tool"] == ["Created a.txt (1 lines)."]
