import asyncio

from karox6.core.session import Session, SessionConfig
from karox6.providers.scripted import ScriptedProvider, Turn


def test_a_new_session_knows_what_the_last_one_in_the_project_did(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    write = ("write", {"file_path": "docs/notes.md", "content": "x"})

    def session(workspace, *turns):
        config = SessionConfig(model="m", workspace=workspace, home=home, memory=True)
        return Session(config, ScriptedProvider(list(turns)))

    async def talk(session, *texts):
        for text in texts:
            async for _ in session.run(text):
                pass
        return [m.content for m in session.messages if m.meta.get("kind") == "memory"]

    first = session(work, Turn(calls=[write]), Turn(text="done"))
    assert asyncio.run(talk(first, "Write the notes\nin markdown")) == []
    second = session(work, Turn(text="ok"), Turn(text="ok"))
    (note,) = asyncio.run(talk(second, "go on", "and on"))  # once, with the first message
    assert note.endswith("'Write the notes', worked on docs/notes.md")
    assert asyncio.run(talk(session(tmp_path, Turn(text="ok")), "go on")) == []  # elsewhere
