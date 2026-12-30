import asyncio
import subprocess
import time

from karox6.core.headstart import head_start, missing_tools, relevant_files
from karox6.core.session import Session, SessionConfig
from karox6.providers.scripted import ScriptedProvider, Turn

TASK = "Session tokens expire too early: `renew_token` ignores the refresh margin of a Session."


def project(root, **files):
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for name, text in files.items():
        path = root / name.replace("__", "/").replace("_py", ".py")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)


AUTH = (
    "import time\n\n\nclass Session:\n    def renew_token(self, margin):\n        return refresh\n"
)


def test_the_file_a_task_is_about_comes_first_with_its_definitions(tmp_path):
    project(tmp_path, app__auth_py=AUTH, app__mail_py="def send(): ...\n", tests__auth_py=AUTH)
    first = relevant_files(TASK, tmp_path).splitlines()[1]
    assert first == "- app/auth.py (renew_token 5)"
    assert "tests/" not in relevant_files(TASK, tmp_path)


def test_a_file_named_in_the_task_beats_one_with_more_of_its_words(tmp_path):
    project(tmp_path, app__auth_py=AUTH * 5, app__clock_py="now = 0\n")
    assert "- app/clock.py" in relevant_files(TASK + " See app/clock.py.", tmp_path).splitlines()[1]
    assert "- app/clock.py" in relevant_files(TASK + " See app.clock.", tmp_path).splitlines()[1]


def test_nothing_is_said_without_words_files_or_time(tmp_path, monkeypatch):
    assert relevant_files(TASK, tmp_path) == ""  # no repository
    project(tmp_path, app__auth_py=AUTH)
    assert relevant_files("fix the error", tmp_path) == ""
    assert relevant_files("Zebra giraffe antelope elephant", tmp_path) == ""
    monkeypatch.setattr("karox6.core.headstart.SECONDS", -1)
    assert relevant_files(TASK, tmp_path) == ""


def test_only_the_first_message_of_a_session_gets_the_files(tmp_path):
    work = tmp_path / "work"
    project(work, app__auth_py=AUTH)
    provider = ScriptedProvider([Turn(text="one"), Turn(text="two")])
    config = SessionConfig(model="m", workspace=work, home=tmp_path / "home", head_start=True)
    session = Session(config, provider)

    async def talk():
        for text in (TASK, TASK):
            async for _ in session.run(text):
                pass

    asyncio.run(talk())
    notes = [m for m in session.messages if m.meta.get("kind") == "head start"]
    assert len(notes) == 1
    assert "app/auth.py" in notes[0].content
    assert session.messages.index(notes[0]) == 1


def test_tools_of_the_project_that_are_missing_are_named(tmp_path, monkeypatch):
    project(tmp_path, app__auth_py=AUTH)
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\n[tool.mypy]\n[tool.tox-uv]\n")
    monkeypatch.setattr("shutil.which", lambda tool, path: "/bin/mypy" if tool == "mypy" else None)
    assert missing_tools(tmp_path) == ["ruff"]
    assert head_start(TASK, tmp_path, tmp_path / "home", "x").endswith("not installed: ruff.")
    assert head_start("hello", tmp_path, tmp_path / "home", "x") == ""


def test_a_new_session_knows_what_the_last_one_in_the_project_did(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    write = ("write", {"file_path": "notes.md", "content": "x"})

    def session(workspace, *turns):
        config = SessionConfig(model="m", workspace=workspace, home=home, head_start=True)
        return Session(config, ScriptedProvider(list(turns)))

    async def talk(session, text):
        async for _ in session.run(text):
            pass
        return [m.content for m in session.messages if m.meta.get("kind") == "head start"]

    first = session(work, Turn(calls=[write]), Turn(text="done"))
    assert asyncio.run(talk(first, "Write the notes\nin markdown")) == []
    (note,) = asyncio.run(talk(session(work, Turn(text="ok")), "go on"))
    assert note.endswith("'Write the notes', worked on notes.md")
    assert asyncio.run(talk(session(tmp_path, Turn(text="ok")), "go on")) == []


def test_odd_tasks_and_files_neither_break_nor_mislead(tmp_path):
    project(
        tmp_path, app__io_py="", app__radio_py="", **{f"many__m{i}_py": "alpha" for i in range(50)}
    )
    assert "- app/io.py" in relevant_files("a app/io.py alpha bravo charlie", tmp_path)
    found = relevant_files("app/radio.py `Zebra` delta ___", tmp_path)
    assert found.splitlines()[1] == "- app/radio.py"
    assert "many/" not in found
    twice = "class A:\n    def renew_token(self): ...\nclass B:\n    def renew_token(self): ...\n"
    (tmp_path / "app" / "io.py").write_text(twice, newline="\n")
    assert "- app/io.py (renew_token 2)" in relevant_files("Исправь renew_token", tmp_path)
    (tmp_path / "app" / "io.py").write_text("export\n" * 100_000)
    began = time.monotonic()
    relevant_files("Исправь renew_token", tmp_path)
    assert time.monotonic() - began < 2
