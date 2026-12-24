"""--fresh-look: a newly built page is looked at in pictures once before finishing."""

from __future__ import annotations

import asyncio

from karox6.core import freshlook
from karox6.core.config import SessionConfig
from karox6.core.messages import Message, Usage
from karox6.core.session import Session
from karox6.providers.base import ModelResponse, ProviderError
from karox6.providers.scripted import ScriptedProvider, Turn
from karox6.tools.browser import PageScreenshotTool

STYLE = "<style>@media (prefers-color-scheme: dark) { body { color: #fff } }</style>"
CODE = "<script>\n" + "function add(a, b) { return a + b; }\n" * 120 + "</script>"
WRITE = Turn(calls=[("write", {"file_path": "index.html", "content": STYLE + CODE})])


class Provider(ScriptedProvider):
    """The scripted conversation, with answers of their own for the two side requests."""

    def __init__(self, turns, read="", look=""):
        super().__init__(turns)
        self.aside = {"finished code": read, "pictures": look}
        self.looks = []

    async def complete(self, request, on_delta=None):
        for word, script in self.aside.items():
            if word in request.system and len(request.messages) == 1:
                answer = script.pop(0) if isinstance(script, list) else script
                self.looks.append(request)
                if isinstance(answer, Exception):
                    raise answer
                usage = Usage(input_tokens=10, output_tokens=5, requests=1)
                return ModelResponse(Message("assistant", answer), usage, "stop", "scripted")
        return await super().complete(request, on_delta)


def run(tmp_path, provider, pictures=(b"\x89PNG1", b"\x89PNG2", b"\x89PNG3"), **options):
    config = SessionConfig(model="test", workspace=tmp_path, home=tmp_path / "home", **options)
    session = Session(config, provider)
    tool = PageScreenshotTool("no-browser")
    seen = []

    async def views(page, shots, wait):
        seen.append((page.name, len(shots)))
        return list(pictures)[: len(shots)]

    tool.views = views
    session._tool_map["page_screenshot"] = tool

    async def collect():
        return [event async for event in session.run("make a page")]

    events = asyncio.run(collect())
    said = [m.content for m in session.messages if m.meta.get("kind") == "fresh_read"]
    return events[-1], said, seen


def test_what_is_seen_goes_back_with_what_is_read(tmp_path):
    turns = [WRITE, Turn(text="built"), Turn(text="fixed")]
    provider = Provider(turns, read="1. add() is wrong", look="1. The icon is huge")
    done, said, seen = run(tmp_path, provider, fresh_read=True, fresh_look=True)
    assert done.final_text == "fixed"
    assert seen == [("index.html", 3)]
    assert len(said) == 1
    assert said[0].index("add() is wrong") < said[0].index("The icon is huge")
    look = next(r for r in provider.looks if "pictures" in r.system)
    assert len(look.messages[0].images) == 3
    assert "make a page" in look.messages[0].content
    assert "Picture 2: the same with the system set to dark" in look.messages[0].content
    assert look.tools == []


def test_the_agent_gets_the_pictures_the_claims_are_about(tmp_path):
    turns = [WRITE, Turn(text="built"), Turn(text="fixed")]
    provider = Provider(turns, look="1. The icon is huge")
    run(tmp_path, provider, fresh_look=True)
    shown = provider.looks[0].messages[0].images
    assert [i["path"] for m in provider.requests[-1].messages for i in m.images] == [
        i["path"] for i in shown
    ]
    work = tmp_path / "read"
    work.mkdir()
    provider = Provider(turns, read="1. add() is wrong", look="NOTHING")
    run(work, provider, fresh_read=True, fresh_look=True)
    assert not any(m.images for m in provider.requests[-1].messages)


def test_nothing_seen_no_picture_or_a_refusal_ends_the_run_as_it_was(tmp_path):
    refused = ProviderError("bad_request", "no image input")
    cases = [("NOTHING", True), (refused, True), ("1. The icon is huge", False)]
    for number, (answer, pictures) in enumerate(cases):
        work = tmp_path / str(number)
        work.mkdir()
        provider = Provider([WRITE, Turn(text="built")], look=answer)
        done, said, _seen = run(
            work, provider, (b"1", b"2", b"3") if pictures else (), fresh_look=True
        )
        assert (done.status, done.final_text, said) == ("completed", "built", [])


def test_after_a_repair_the_page_is_compared_with_itself_once(tmp_path):
    repair = Turn(calls=[("write", {"file_path": "index.html", "content": STYLE + CODE + "<p>"})])
    turns = [WRITE, Turn(text="built"), repair, Turn(text="mended"), repair, Turn(text="done")]
    provider = Provider(turns, look=["1. The icon is huge", "1. The lines moved", "never asked"])
    done, said, seen = run(tmp_path, provider, fresh_look=True)
    assert (done.final_text, len(seen), len(provider.looks)) == ("done", 2, 2)
    assert "The lines moved" in said[1]
    assert "undoing" in said[1]
    second = provider.looks[1].messages[0]
    assert len(second.images) == 6
    assert second.images[0] == provider.looks[0].messages[0].images[0]
    assert "Picture 3: BEFORE, picture 4: AFTER (the same with the system set to dark)" in (
        second.content
    )


def test_no_second_look_when_nothing_was_changed(tmp_path):
    turns = [WRITE, Turn(text="built"), Turn(text="the claim is wrong")]
    provider = Provider(turns, look=["1. The icon is huge", "never asked"])
    done, said, seen = run(tmp_path, provider, fresh_look=True)
    assert (done.final_text, len(said), len(seen)) == ("the claim is wrong", 1, 1)


def test_off_unless_asked(tmp_path):
    provider = Provider([WRITE, Turn(text="built")], look="1. The icon is huge")
    done, said, seen = run(tmp_path, provider)
    assert (done.final_text, said, seen) == ("built", [], [])


def test_which_page_and_which_pictures():
    assert freshlook.page_of(["a.js", "about.html"]) == "about.html"
    assert freshlook.page_of(["x/index.html", "index.html", "b.html"]) == "index.html"
    assert freshlook.page_of(["a.html", "b.html"]) is None
    assert freshlook.page_of(["a.py"]) is None
    assert len(freshlook.views({"index.html": "<p>"})) == 2
    assert len(freshlook.views({"index.html": "", "s.css": "prefers-color-scheme"})) == 3
    assert freshlook.claims("**Nothing.**") == ""
    assert freshlook.claims("Nothing is centred: 1. The icon") != ""
