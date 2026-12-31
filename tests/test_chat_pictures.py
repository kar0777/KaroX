"""Pictures in a message, and /copy."""

from __future__ import annotations

import asyncio
from pathlib import Path

from tests.chat_kit import chat, png
from tests.scripted import Turn

from karox6 import clipboard
from karox6.chat_features import find_images, last_code_block, picture_chip
from karox6.core.messages import Message
from karox6.core.store import SessionStore
from karox6.providers.anthropic import AnthropicProvider
from karox6.providers.base import ModelRequest
from karox6.providers.gemini import GeminiProvider
from karox6.providers.openai_chat import to_wire
from karox6.providers.openai_responses import OpenAIResponsesProvider


def test_a_picture_named_in_the_message_is_attached_and_kept_with_the_session(tmp_path):
    ws = tmp_path / "ws"
    png(ws / "shots" / "bug.png", 3, 2)
    app, provider, term, _ = chat(
        tmp_path,
        [Turn(text="I see it"), Turn(text="still")],
        ["why? @shots/bug.png", "and now?", "/quit"],
    )
    user = provider.requests[0].messages[-1]
    assert user.content == "why? [image 1]"
    assert len(user.images) == 1
    stored = Path(user.images[0]["path"])
    assert stored.parent == app.session.store.dir / "images"
    assert stored.read_bytes() == (ws / "shots" / "bug.png").read_bytes()
    assert user.images[0]["media_type"] == "image/png"
    assert "[picture 1: 3x2 PNG, " in term.text
    # the picture stays in the conversation on later requests and after a resume
    assert provider.requests[1].messages[0].images == user.images
    saved = SessionStore.load(tmp_path / "home", app.session.session_id)
    assert saved.messages[0].images == user.images


def test_finding_pictures_in_a_message(tmp_path):
    png(tmp_path / "a.png")
    png(tmp_path / "my shots" / "b c.JPG")
    absolute = png(tmp_path / "abs.webp")
    found = find_images(f'see @a.png and "my shots/b c.JPG" and {absolute} and @a.png', tmp_path)
    assert [p.name for p in found.paths] == ["a.png", "b c.JPG", "abs.webp"]
    assert found.text == "see [image 1] and [image 2] and [image 3] and [image 1]"
    # a bare name in a sentence is not an attachment; a missing @picture is said
    assert find_images("please fix a.png and logo.png", tmp_path).paths == []
    missing = find_images("look @nope.png", tmp_path)
    assert missing.paths == []
    assert missing.warnings == ["skipped @nope.png (no such picture)"]
    (tmp_path / "huge.png").write_bytes(b"x" * (5 * 1024 * 1024 + 1))
    big = find_images("@huge.png", tmp_path)
    assert big.paths == []
    assert "pictures up to 5 MB" in big.warnings[0]
    # numbering continues after pictures that are already waiting (from /paste)
    assert find_images("@a.png", tmp_path, already=2).text == "[image 3]"


def test_pictures_on_the_wire_for_every_provider(tmp_path):
    picture = png(tmp_path / "p.png")
    data = __import__("base64").b64encode(picture.read_bytes()).decode()
    image = {"path": str(picture), "media_type": "image/png"}
    gone = {"path": str(tmp_path / "deleted.png"), "media_type": "image/png"}
    message = Message("user", "what is this?", images=[image, gone])
    request = ModelRequest("m", "sys", [message])

    wire = to_wire(message)
    assert wire["content"][0] == {"type": "text", "text": "what is this?"}
    assert wire["content"][1]["image_url"]["url"] == f"data:image/png;base64,{data}"
    assert wire["content"][2] == {
        "type": "text",
        "text": "[image deleted.png is no longer available]",
    }
    assert to_wire(Message("user", "plain")) == {"role": "user", "content": "plain"}

    blocks = AnthropicProvider("https://x").build_body(request)["messages"][0]["content"]
    assert blocks[0] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": data},
    }
    assert [b["type"] for b in blocks] == ["image", "text", "text"]
    assert blocks[-1]["text"] == "what is this?"

    parts = GeminiProvider("https://x").build_body(request)["contents"][0]["parts"]
    assert parts[0] == {"inlineData": {"mimeType": "image/png", "data": data}}
    assert parts[-1]["text"] == "what is this?"

    items = OpenAIResponsesProvider("https://x").build_body(request)["input"][0]["content"]
    assert items[0] == {"type": "input_text", "text": "what is this?"}
    assert items[1] == {"type": "input_image", "image_url": f"data:image/png;base64,{data}"}


def test_paste_keeps_the_clipboard_picture_for_the_next_message(tmp_path, monkeypatch):
    def grab(target):
        return png(target, 4, 4)

    monkeypatch.setattr(clipboard, "grab_image", grab)
    _, provider, term, _ = chat(tmp_path, [Turn(text="ok")], ["/paste", "what is on it?", "/quit"])
    assert "[picture 1: 4x4 PNG, " in term.text
    user = provider.requests[0].messages[-1]
    assert len(user.images) == 1
    assert user.content == "what is on it?"

    def nothing(target):
        raise clipboard.ClipboardError("the clipboard holds no picture")

    monkeypatch.setattr(clipboard, "grab_image", nothing)
    _, provider, term, _ = chat(tmp_path, [Turn(text="ok")], ["/paste", "hello", "/quit"])
    assert "the clipboard holds no picture" in term.text
    assert provider.requests[0].messages[-1].images == []


def test_picture_chip_names_kind_size_and_dimensions(tmp_path):
    path = png(tmp_path / "shot.png", 4, 3)
    size = path.stat().st_size
    assert picture_chip(path, 1) == f"[picture 1: 4x3 PNG, {size} B]"
    assert picture_chip(path, 2).startswith("[picture 2:")
    other = tmp_path / "scan.jpg"
    other.write_bytes(b"x" * 2048)
    assert picture_chip(other, 3) == "[picture 3: JPG, 2 KB]"
    assert picture_chip(tmp_path / "gone.png", 1) == "[picture 1: PNG, 0 B]"


def test_last_code_block_takes_the_last_fenced_block():
    text = "one\n```py\nprint(1)\n```\ntwo\n```\nprint(2)\nprint(3)\n```\nend"
    assert last_code_block(text) == "print(2)\nprint(3)"
    assert last_code_block("no blocks here") is None


def test_copy_puts_the_last_answer_or_its_code_on_the_clipboard(tmp_path):
    copied = []
    answer = "here is how:\n```py\nprint('hi')\n```\nuse it well"
    _, _, term, _ = chat(
        tmp_path,
        [Turn(text="first answer"), Turn(text=answer)],
        ["one", "two", "/copy", "/copy code", "/copy 2", "/copy 9", "/copy x", "/quit"],
        copy_to_clipboard=lambda text: copied.append(text) or "fake",
    )
    assert copied == [answer, "print('hi')", "first answer"]
    assert "copied" in term.text
    assert "(code block)" in term.text
    assert "there is no answer 9 (only 2 so far)" in term.text
    assert "usage: /copy" in term.text


def test_copy_without_an_answer_says_so_and_a_clipboard_error_is_shown(tmp_path):
    from karox6.clipboard import ClipboardError

    def refuse(_text):
        raise ClipboardError("no clipboard tool found: install wl-copy")

    _, _, term, _ = chat(
        tmp_path, [], ["/copy", "hi", "/copy", "/copy code", "/quit"], copy_to_clipboard=refuse
    )
    assert "nothing to copy yet" in term.text
    assert "no clipboard tool found" in term.text  # the real error, said readably
    assert "the last answer has no code block" in term.text


def test_a_picture_pasted_while_the_answer_streams_is_told_after_it(tmp_path, monkeypatch):
    monkeypatch.setattr(clipboard, "grab_image", lambda target: png(target, 4, 4))
    app, _, term, _ = chat(tmp_path, [], ["/quit"])
    app.work.turn_running, app.view.stream = True, "text"
    asyncio.run(app.images.paste())
    assert "goes with your" not in term.text
    assert "goes with your" in "".join(app.work._held)
