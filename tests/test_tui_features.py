"""Completion, file mentions and commands of the chat."""

from __future__ import annotations

import asyncio

from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output.defaults import DummyOutput
from tests.scripted import Turn
from tests.tui_kit import FakeTerm, make_app

from karox6.chat_commands import COMMANDS
from karox6.chat_completer import build_completer
from karox6.chat_input import build_prompt_session
from karox6.chat_mentions import expand_file_mentions
from karox6.tools import globs


def _complete(completer, text):
    doc = Document(text, cursor_position=len(text))
    return list(completer.get_completions(doc, CompleteEvent()))


def test_slash_command_and_argument_completion(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    home = tmp_path / "home"
    # Save a session so /resume completion can suggest it.
    term = FakeTerm(["fix login flow", "/quit"])
    app, _ = make_app(tmp_path, [Turn(text="done")], term)
    asyncio.run(app.run())
    saved_id = app.session.session_id

    completer = build_completer(workspace=ws, home=home)

    all_cmds = _complete(completer, "/")
    names = [c.text for c in all_cmds]
    assert names == [spec.name for spec in COMMANDS]
    assert all(c.display_meta_text for c in all_cmds)

    co = {c.text: c.display_meta_text for c in _complete(completer, "/co")}
    assert set(co) == {"/cost", "/compact", "/copy"}
    assert "token" in co["/cost"].lower()
    assert "cop" in co["/copy"].lower()

    ex = [c.text for c in _complete(completer, "/ex")]
    assert ex == ["/export", "/exit"]

    approve = {c.text: c.display_meta_text for c in _complete(completer, "/approve ")}
    assert set(approve) == {"ask", "allow", "deny"}
    assert all(approve.values())

    bridge = [c.text for c in _complete(completer, "/bridge s")]
    assert bridge == ["stop"]

    reasoning = [c.text for c in _complete(completer, "/reasoning ")]
    assert reasoning == ["show", "hide"]

    resumes = {c.text: c.display_meta_text for c in _complete(completer, "/resume ")}
    assert "last" in resumes
    assert saved_id in resumes
    assert "fix login flow" in resumes[saved_id]


def test_at_file_mention_completion(tmp_path, monkeypatch):

    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
    (ws / "notes file.md").write_text("# notes\n", encoding="utf-8")
    (ws / "__pycache__").mkdir()
    (ws / "__pycache__" / "junk.pyc").write_bytes(b"x")

    scans = []
    original_list_files = globs.list_files

    def list_files(root):
        scans.append(root)
        return original_list_files(root)

    monkeypatch.setattr(globs, "list_files", list_files)
    completer = build_completer(workspace=ws)
    assert _complete(completer, "/he")[0].text == "/help"
    assert scans == []

    all_files = [c.text for c in _complete(completer, "check @")]
    assert scans == [ws]
    assert "@src/app.py" in all_files
    assert '@"notes file.md"' in all_files
    assert not any("__pycache__" in item for item in all_files)

    by_base = _complete(completer, "edit @app")
    assert by_base[0].text == "@src/app.py"
    assert by_base[0].display_meta_text  # file size hint

    # Emails must not trigger @file completion.
    assert _complete(completer, "mail user@app") == []


def test_file_mention_expansion_and_safety(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "my file.txt").write_text("hello spaces\n", encoding="utf-8")
    (ws / "bin.dat").write_bytes(b"\x00\x01\x02")
    outside = tmp_path / "secret.txt"
    outside.write_text("top secret\n", encoding="utf-8")

    res = expand_file_mentions(
        'Check @src/a.py, @"my file.txt", @src/a.py, @dataclass and user@example.com.', ws
    )
    assert [rel for rel, *_ in res.attached] == ["src/a.py", "my file.txt"]
    assert res.warnings == []
    assert '<attached_file path="src/a.py">\nx = 1\n\n</attached_file>' in res.text
    assert '<attached_file path="my file.txt">\nhello spaces\n\n</attached_file>' in res.text
    assert res.text.count('<attached_file path="src/a.py">') == 1  # deduplicated

    bad = expand_file_mentions("Read @../secret.txt @src @bin.dat", ws)
    assert bad.attached == []
    assert any("outside workspace" in w for w in bad.warnings)
    assert any("directory" in w for w in bad.warnings)
    assert any("binary file" in w for w in bad.warnings)

    # Truncation cap
    monkeypatch.setattr("karox6.chat_mentions.MENTION_MAX_BYTES", 10)
    big = expand_file_mentions("Look at @my file.txt and @src/a.py", ws)
    (ws / "big.txt").write_text("a" * 50, encoding="utf-8")
    trunc = expand_file_mentions("Look at @big.txt", ws)
    assert trunc.attached[0][3] is True
    assert "truncated" in trunc.text
    assert big.warnings == []


def test_turn_attaches_mentioned_file_and_observes_it(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "hello.py"
    target.write_text("VALUE = 42\n", encoding="utf-8")
    term = FakeTerm(["Explain @hello.py", "/quit"])
    app, provider = make_app(tmp_path, [Turn(text="It sets VALUE.")], term)

    asyncio.run(app.run())

    sent = provider.requests[0].messages[0].content
    assert '<attached_file path="hello.py">' in sent
    assert "VALUE = 42" in sent
    assert "attached: hello.py" in term.text
    assert app.session.files.seen(target)


def test_prompt_session_multiline_paste_and_ctrl_r_history(tmp_path):
    hist_path = tmp_path / "home" / "chat_history"
    ws = tmp_path / "ws"
    ws.mkdir()

    async def scenario():
        with create_pipe_input() as inp:
            sess = build_prompt_session(
                history=hist_path, workspace=ws, input=inp, output=DummyOutput()
            )
            # Alt+Enter inserts a newline; Enter submits.
            t1 = asyncio.create_task(sess.prompt_async("> "))
            await asyncio.sleep(0.02)
            inp.send_text("first line\x1b\rsecond line\r")
            assert await t1 == "first line\nsecond line"

            # Ctrl+J inserts a newline; Enter submits.
            t2 = asyncio.create_task(sess.prompt_async("> "))
            await asyncio.sleep(0.02)
            inp.send_text("alpha\nbeta\r")
            assert await t2 == "alpha\nbeta"

            # Bracketed paste stays one single message.
            t3 = asyncio.create_task(sess.prompt_async("> "))
            await asyncio.sleep(0.02)
            inp.send_text("\x1b[200~p1\np2\np3\x1b[201~\r")
            assert await t3 == "p1\np2\np3"

            # Trailing backslash + Enter continues on next line.
            t4 = asyncio.create_task(sess.prompt_async("> "))
            await asyncio.sleep(0.02)
            inp.send_text("part1\\\rpart2\r")
            assert await t4 == "part1\npart2"

        # New session loads persistent FileHistory and Ctrl+R searches it.
        with create_pipe_input() as inp2:
            sess2 = build_prompt_session(
                history=hist_path, workspace=ws, input=inp2, output=DummyOutput()
            )
            t5 = asyncio.create_task(sess2.prompt_async("> "))
            async with asyncio.timeout(20):  # a thread reads the history file
                while len(sess2.default_buffer._working_lines) < 5:
                    await asyncio.sleep(0.01)
            inp2.send_text("\x12alpha\r\r")
            assert await t5 == "alpha\nbeta"

    asyncio.run(scenario())
    assert hist_path.is_file()


def test_inline_prompt_completion_refreshes_after_backspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()

    async def scenario():
        with create_pipe_input() as inp:
            sess = build_prompt_session(workspace=ws, input=inp, output=DummyOutput(), skills=False)
            task = asyncio.create_task(sess.prompt_async("> "))
            await asyncio.sleep(0.02)
            buf = sess.default_buffer

            inp.send_text("/")
            # completions arrive asynchronously: the state can exist while still empty
            for _ in range(500):
                if buf.complete_state is not None and len(buf.complete_state.completions) > 10:
                    break
                await asyncio.sleep(0.01)
            assert buf.complete_state is not None
            full_count = len(buf.complete_state.completions)
            assert full_count > 10

            inp.send_text("b")
            for _ in range(500):
                if (
                    buf.text == "/b"
                    and buf.complete_state is not None
                    and [c.text for c in buf.complete_state.completions] == ["/bridge"]
                ):
                    break
                await asyncio.sleep(0.01)
            assert buf.complete_state is not None
            assert [c.text for c in buf.complete_state.completions] == ["/bridge"]

            inp.send_text("\x7f")
            for _ in range(500):
                if (
                    buf.text == "/"
                    and buf.complete_state is not None
                    and len(buf.complete_state.completions) == full_count
                ):
                    break
                await asyncio.sleep(0.01)
            assert buf.complete_state is not None
            assert len(buf.complete_state.completions) == full_count

            inp.send_text("\r")
            assert await task == "/"

    asyncio.run(scenario())


def test_skill_completion_follows_the_chat_setting(tmp_path, monkeypatch):
    monkeypatch.delenv("KAROX_SKILLS")  # the setting decides
    for var in ("HOME", "USERPROFILE"):  # not the user's own ~/.claude/skills
        monkeypatch.setenv(var, str(tmp_path / "nobody"))
    ws = tmp_path / "ws"
    skill = ws / ".karox" / "skills" / "deploy"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: ship it\n---\nsteps\n", encoding="utf-8"
    )
    home = tmp_path / "home"
    on = [c.text for c in _complete(build_completer(workspace=ws, home=home), "/dep")]
    assert on == ["/deploy"]
    off = build_completer(workspace=ws, home=home, skills=False)
    assert [c.text for c in _complete(off, "/dep")] == []
