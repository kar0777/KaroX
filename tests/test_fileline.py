"""``[[file:PATH]]`` in a reply: the text of a file the session wrote, not written twice."""

import asyncio

import pytest

from karox6.core import events as ev
from karox6.core.fileline import FileLines
from karox6.core.session import Session, SessionConfig
from karox6.providers.base import Delta
from karox6.providers.scripted import ScriptedProvider, Turn

FILES = {
    "a.html": "<p>one</p>\n<p>two</p>\n",
    "mark.md": "x [[file:a.html]]\n[[file:a.html]]\n",  # its own marks stay
}


@pytest.mark.parametrize(
    ("said", "shown"),
    [
        ("```html\n[[file:a.html]]\n```", "```html\n<p>one</p>\n<p>two</p>\n```"),
        ("[[file: a.html ]]", "<p>one</p>\n<p>two</p>"),
        ("[[file:other.html]]\n", "[[file:other.html]]\n"),  # not a file it may show
        # among other words it names the file: the user is not to see the marks
        ("see [[file:a.html]] there", "see a.html there"),
        ("It is [[file:a.html]].\n[[file:a.html]] is new", "It is a.html.\na.html is new"),
        ("a [[file:other.html]] [[b]] [[file:x\n[[", "a [[file:other.html]] [[b]] [[file:x\n[["),
        ("[[file:mark.md]]\nin [[file:mark.md]]", "x [[file:a.html]]\n[[file:a.html]]\nin mark.md"),
        ("[[a, b], [c]]\n\n[x] [", "[[a, b], [c]]\n\n[x] ["),
        ("plain\n", "plain\n"),
    ],
)
def test_the_line_becomes_the_text_however_it_is_streamed(said, shown):
    assert FileLines(FILES.get).expand(said) == shown
    for size in (1, 2, 3, 7, 100):
        lines = FileLines(FILES.get)
        out = [lines.feed(said[i : i + size]) for i in range(0, len(said), size)]
        assert "".join(out) + lines.flush() == shown


def test_other_text_is_not_held_back():
    lines = FileLines(FILES.get)
    assert lines.feed("Hel") == "Hel"
    assert lines.feed("lo\n[") == "lo\n"
    assert lines.feed("1] done") == "[1] done"
    assert lines.feed(" a[") == " a"
    assert lines.feed("0] and [[fi") == "[0] and "
    assert lines.feed("ne]]") == "[[fine]]"


class _Streaming(ScriptedProvider):
    async def complete(self, request, on_delta=None):
        response = await super().complete(request)
        text = response.message.content
        for start in range(0, len(text), 5):
            on_delta(Delta("text", text[start : start + 5]))
        return response


def _run(tmp_path, turns):
    provider = _Streaming(turns)
    config = SessionConfig(
        model="test", workspace=tmp_path, home=tmp_path / "home", stream_deltas=True
    )
    session = Session(config, provider)

    async def collect():
        return [event async for event in session.run("Reply with the complete file only.")]

    return asyncio.run(collect()), session


def test_a_reply_gives_the_user_the_file_the_session_wrote(tmp_path):
    page = "<!doctype html>\n" + "<p>line</p>\n" * 1000
    (tmp_path / "secret.txt").write_text("key", encoding="utf-8")
    reply = "```html\n[[file:page.html]]\n```\n[[file:secret.txt]]"
    turns = [
        Turn(calls=[("write", {"file_path": "page.html", "content": page})]),
        Turn(calls=[("write", {"file_path": "small.txt", "content": "x"})]),
        Turn(text=reply),
    ]
    events, session = _run(tmp_path, turns)
    told = [e.output for e in events if isinstance(e, ev.ToolFinished)]
    assert "[[file:page.html]]" in told[0]
    assert "[[file:" not in told[1]  # a short file is quickly written again
    # a file the session did not write stays a name
    wanted = f"```html\n{page.rstrip()}\n```\n[[file:secret.txt]]"
    assert events[-1].final_text == wanted
    assert [e.text for e in events if isinstance(e, ev.AssistantMessage)][-1] == wanted
    assert "".join(e.text for e in events if isinstance(e, ev.TextDelta)) == wanted
    # the conversation keeps the short line
    assert session.messages[-1].content == reply


def test_a_resumed_session_still_knows_its_files(tmp_path):
    page = "<p>line</p>\n" * 1000
    (tmp_path / "secret.txt").write_text("key", encoding="utf-8")
    turns = [
        Turn(calls=[("write", {"file_path": "page.html", "content": page})]),
        Turn(calls=[("write", {"file_path": "secret.txt", "content": "x"})]),  # refused: unread
        Turn(text="```html\n[[file:page.html]]\n```"),
    ]
    _, session = _run(tmp_path, turns)
    config = SessionConfig(model="test", workspace=tmp_path, home=tmp_path / "home")
    again = Session(config, ScriptedProvider([]), messages=session.messages)
    assert again.with_files(session.messages[-1].content) == f"```html\n{page.rstrip()}\n```"
    assert again.with_files("[[file:secret.txt]]") == "[[file:secret.txt]]"
