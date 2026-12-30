import asyncio
import subprocess

from karox6.core.relevant import relevant_files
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
    monkeypatch.setattr("karox6.core.relevant.SECONDS", -1)
    assert relevant_files(TASK, tmp_path) == ""


def test_only_the_first_message_of_a_session_gets_the_files(tmp_path):
    work = tmp_path / "work"
    project(work, app__auth_py=AUTH)
    provider = ScriptedProvider([Turn(text="one"), Turn(text="two")])
    config = SessionConfig(model="m", workspace=work, home=tmp_path / "home", find_files=True)
    session = Session(config, provider)

    async def talk():
        for text in (TASK, TASK):
            async for _ in session.run(text):
                pass

    asyncio.run(talk())
    notes = [m for m in session.messages if m.meta.get("kind") == "files"]
    assert len(notes) == 1
    assert "app/auth.py" in notes[0].content
    assert session.messages.index(notes[0]) == 1
