import asyncio
from dataclasses import dataclass, field

import pytest
from tests.scripted import ScriptedProvider, Turn

from karox6.core.config import SessionConfig
from karox6.core.session import Session
from karox6.tools.base import ToolResult


@dataclass
class Browser:
    name: str = "browser"
    description: str = "Every action of the browser at length."
    read_only: bool = False
    ran: list[dict] = field(default_factory=list)
    parameters: dict = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {"action": {"type": "string"}},
            "required": ["action"],
        }
    )

    async def run(self, args, ctx):
        self.ran.append(args)
        return ToolResult("opened")


@pytest.mark.parametrize(
    ("file", "brief"), [("main.py", True), ("index.html", False), (None, False)]
)
def test_the_browser_is_explained_when_it_is_needed(tmp_path, file, brief):
    work = tmp_path / "work"
    work.mkdir()
    if file:
        (work / file).write_text("x", encoding="utf-8")
    tool = Browser()
    turns = [Turn(calls=[("browser", {})]), Turn(calls=[("browser", {"action": "open"})])]
    provider = ScriptedProvider([*turns, Turn(text="done")])
    config = SessionConfig(model="m", workspace=work, home=tmp_path / "home")
    session = Session(config, provider, tools=[tool])

    async def run():
        async for _ in session.run("look at the page"):
            pass

    asyncio.run(run())
    (told,) = provider.requests[0].tools
    assert ("at length" not in told.description) == brief
    first, second = (m for m in session.messages if m.role == "tool")
    assert (tool.description in first.content) == brief
    assert first.is_error != brief
    assert second.content == "opened"
    assert tool.ran == [{"action": "open"}]  # the question ran nothing


def test_a_wrong_call_stays_an_error_and_brings_the_description(tmp_path):
    (tmp_path / "main.py").write_text("x", encoding="utf-8")
    tool = Browser()
    provider = ScriptedProvider([Turn(calls=[("browser", {"action": None})]), Turn(text="done")])
    config = SessionConfig(model="m", workspace=tmp_path, home=tmp_path / "home")
    session = Session(config, provider, tools=[tool])

    async def run():
        async for _ in session.run("look at the page"):
            pass

    asyncio.run(run())
    (answer,) = (m for m in session.messages if m.role == "tool")
    assert answer.is_error
    assert "corrected arguments" in answer.content
    assert tool.description in answer.content
