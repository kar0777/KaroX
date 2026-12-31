"""Input, long sessions and errors in a real terminal."""

from __future__ import annotations

import sys

import pytest
from tests.fake_model import Reply
from tests.terminal_kit import (
    SRC,
    Launcher,
    launch,  # noqa: F401
    typed,
    typed_in,
)

if sys.platform == "win32":
    pytest.importorskip("winpty")


def test_completion_multiline_history_and_search(launch: Launcher) -> None:
    chat = launch.start([Reply(text=f"answer {n}") for n in range(1, 6)])
    t = chat.term
    size = (chat.ws / "hello.py").stat().st_size  # 13 bytes where text files end lines in CRLF
    t.send("look at @he")
    t.wait(f"@hello.py  {size} B")
    t.key("tab")
    t.wait(lambda _s: typed(t)[-1:] == ["› look at @hello.py"])
    t.key("enter")  # takes the completion, does not send
    assert len(chat.model.requests) == 0
    t.key("enter")
    t.wait(f"attached: hello.py ({size} B)")
    t.wait("answer 1")
    assert '<attached_file path="hello.py">' in str(chat.last_user_message())
    t.send("@зам")
    t.wait("@docs/заметки.md")
    t.key("tab", "enter", "enter")
    t.wait("answer 2")
    assert "# Заметки" in str(chat.last_user_message())
    t.send("/")
    t.wait("start a fresh session")
    t.send("un")
    t.wait("take back the last turn")
    t.key("esc", "backspace", "backspace", "backspace")
    t.wait(lambda _s: typed(t)[-1:] == ["›"])
    # three ways to break a line, one message
    t.send("line one")
    t.key("alt-enter")
    t.send("line two")
    t.key("ctrl-j")
    t.send("line three\\")
    t.key("enter")
    t.send("line four")
    t.wait(lambda _s: typed(t) == ["› line one", "… line two", "… line three", "… line four"])
    t.key("enter")
    t.wait("answer 3")
    assert chat.last_user_message() == "line one\nline two\nline three\nline four"
    t.key("up")
    t.wait(lambda _s: typed(t)[-1:] == ["… line four"])  # history brings the whole message back
    t.key("ctrl-c")
    t.key("ctrl-r")
    t.send("look")
    t.wait("I-search backward: look")
    t.key("enter")
    t.wait(lambda _s: typed(t)[-1:] == ["› look at @hello.py"])
    t.key("ctrl-c")


def test_pasted_lines_are_one_message(launch: Launcher) -> None:
    chat = launch.start([Reply(text="got the paste"), Reply(text="got the second")])
    t = chat.term
    t.paste("bracketed one\nbracketed two\nbracketed three")
    t.wait(lambda _s: typed(t)[-1:] == ["… bracketed three"])
    assert len(chat.model.requests) == 0  # a paste never sends by itself
    t.key("enter")
    t.wait("got the paste")
    assert chat.last_user_message() == "bracketed one\nbracketed two\nbracketed three"
    # A terminal without bracketed paste sends the same text as plain keys.
    t.send("plain one\rplain two\rplain three")
    t.wait(lambda _s: typed(t)[-1:] == ["… plain three"])
    assert len(chat.model.requests) == 1  # was: every line sent as a message of its own
    t.key("enter")
    t.wait("got the second")
    assert chat.last_user_message() == "plain one\nplain two\nplain three"


def test_a_picture_named_in_the_message_reaches_the_model(launch: Launcher) -> None:
    sys.path.insert(0, str(SRC))
    from karox6.tools.png import encode_png

    (launch.ws / "shot.png").write_bytes(encode_png(4, 3, bytes([10, 200, 30]) * 12))
    chat = launch.start([Reply(text="a green rectangle")])
    chat.turn("what is on @shot.png ?")
    assert "[picture 1: 4x3 PNG, " in chat.term.text()
    content = chat.last_user_message()
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "what is on [image 1] ?"}
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,iVBOR")


def test_a_long_paste_is_a_placeholder_and_one_message(launch: Launcher) -> None:
    chat = launch.start([Reply(text="read the paste")])
    t = chat.term
    data = "\n".join(f"line {i} of a long paste" for i in range(1, 5001))
    t.send("\x1b[200~")
    for i in range(0, len(data), 8192):  # a real paste arrives in chunks
        t.send(data[i : i + 8192])
    t.send("\x1b[201~")
    t.wait(lambda _s: any("[pasted 5,000 lines · " in line for line in typed(t)), 30)
    assert "line 1 of a long paste" not in t.text()  # the payload stays out of the editor
    assert len(chat.model.requests) == 0  # a paste never sends by itself
    t.key("enter")
    t.wait("read the paste")
    assert chat.last_user_message() == data


def test_ctrl_v_pastes_clipboard_text_and_attaches_pictures(launch: Launcher) -> None:
    sys.path.insert(0, str(SRC))
    from karox6.tools.png import encode_png

    clip = launch.tmp / "clip"
    clip.mkdir()
    (clip / "text").write_text("text off the clipboard", encoding="utf-8")
    chat = launch.start(
        [Reply(text="got the text"), Reply(text="two pictures")],
        env=launch.env(KAROX_FAKE_CLIPBOARD=str(clip)),
    )
    t = chat.term
    t.send("\x16")  # Ctrl+V
    t.wait(lambda _s: typed(t)[-1:] == ["› text off the clipboard"])
    t.key("enter")
    t.wait("got the text")
    assert chat.last_user_message() == "text off the clipboard"
    # A clipboard with a picture but no text attaches it instead. Windows Terminal
    # sends nothing at all for Ctrl+V then, so an empty bracketed paste is how the
    # ask arrives there; on POSIX an empty paste is just empty and Ctrl+V asks.
    (clip / "text").unlink()
    (clip / "image.png").write_bytes(encode_png(4, 3, bytes([10, 200, 30]) * 12))
    t.send("\x1b[200~\x1b[201~")
    if sys.platform != "win32":
        t.send("\x16")
    t.wait("[picture 1: 4x3 PNG, ")
    t.send("\x16")
    t.wait("[picture 2: 4x3 PNG, ")
    chat.turn("two pictures")
    content = chat.last_user_message()
    assert isinstance(content, list)
    assert len(content) == 3
    assert content[0] == {"type": "text", "text": "two pictures"}
    assert all(
        part["image_url"]["url"].startswith("data:image/png;base64,iVBOR") for part in content[1:]
    )


def test_drag_selecting_the_answer_copies_plain_text(launch: Launcher) -> None:
    clip = launch.tmp / "clip"
    clip.mkdir()
    chat = launch.start(
        [Reply(text="the quick brown fox jumped")], env=launch.env(KAROX_FAKE_CLIPBOARD=str(clip))
    )
    t = chat.term
    chat.turn("a sentence please")
    row, col = next((i, line.index("quick")) for i, line in enumerate(t.lines()) if "quick" in line)
    y, x = row + 1, col + 1  # the terminal counts rows and columns from 1
    t.send(f"\x1b[<0;{x};{y}M")  # left button down
    t.send(f"\x1b[<32;{x + 11};{y}M")  # drag 11 cells right
    t.send(f"\x1b[<0;{x + 11};{y}m")  # release: the selection is copied
    t.wait("copied ", 15)
    copied = (clip / "text").read_text(encoding="utf-8")
    assert "quick brown" in copied
    assert all(ch not in copied for ch in "│╭╮╰╯─")  # plain text, no frame pieces


def test_copy_put_answers_and_code_on_the_clipboard(launch: Launcher) -> None:
    clip = launch.tmp / "clip"
    clip.mkdir()
    chat = launch.start(
        [Reply(text="here is the code\n\n```python\nsome_code()\n```\n"), Reply(text="2nd")],
        env=launch.env(KAROX_FAKE_CLIPBOARD=str(clip)),
    )
    t = chat.term
    t.line("/copy")
    t.wait("nothing to copy yet")
    chat.turn("give me code")
    t.line("/copy")
    t.wait("copied ")
    assert (clip / "text").read_text(encoding="utf-8") == (
        "here is the code\n\n```python\nsome_code()\n```"
    )
    t.line("/copy code")
    t.wait(lambda _s: (clip / "text").read_text(encoding="utf-8") == "some_code()", 15)
    chat.turn("another")
    t.line("/copy 2")
    t.wait(lambda _s: (clip / "text").read_text(encoding="utf-8").startswith("here is"), 15)
    t.line("/copy bogus")
    t.wait("usage: /copy, /copy code or /copy N")


def test_long_output_scrolls_and_survives_resizing(launch: Launcher) -> None:
    text = "\n".join(f"строка {i}: " + "слово " * (i % 9 + 1) for i in range(1, 121))
    wide = "wide: 日本語のテキスト and emoji 🙂 and a tab\there " + "x" * 150
    chat = launch.start([Reply(text=text, chunk_size=200), Reply(text=wide)], rows=24, cols=80)
    t = chat.term

    # Each step is judged in one look: a second one may meet a screen half drawn again.
    def at_the_end(screen: str) -> bool:
        last = screen.split("\n")[-7]
        return last.startswith("строка 120: слово") and "lines below" not in screen

    chat.turn("long output please")
    t.wait(at_the_end)
    t.key("pageup")  # a page: 19 rows less 2
    t.wait(lambda s: "↑ 17 lines below (end)" in s and "строка 100:" in s)
    t.key("ctrl-home")
    t.wait(lambda s: s.startswith("╭─ KaroX") and "› long output please" in s)
    t.key("end")
    t.wait(at_the_end)
    for _ in range(5):  # the mouse wheel, as terminals report it
        t.send("\x1b[<64;10;10M")
    t.wait("↑ 15 lines below (end)")
    t.key("ctrl-end")
    t.wait(at_the_end)
    for rows, cols in ((30, 120), (14, 46), (24, 80)):
        t.resize(rows, cols)

        # The chat draws twice after a resize, and the screen is blank in between.
        def whole(screen: str, cols: int = cols) -> bool:
            lines = screen.split("\n")
            bar = lines[-1]  # narrow: model and approvals stay
            return (
                any(line.startswith("строка 120:") for line in lines)
                and bar.strip().startswith("fake")
                and bar.endswith("ask")
                and len(bar) <= cols
                and typed_in(lines) == ["›"]
            )

        t.wait(whole)
    chat.turn("wide characters")
    # 45 cells before the tab (wide characters count twice): the next stop is cell 48
    screen = t.wait("日本語のテキスト and emoji 🙂 and a tab   here")
    assert all(len(line) <= 80 for line in screen.split("\n"))


def test_provider_errors_are_sentences_with_a_next_step(launch: Launcher) -> None:
    replies = [
        Reply(status=401, body='{"error": {"message": "Incorrect API key provided: sk-***"}}'),
        Reply(
            status=429,
            body='{"error": {"message": "Rate limit reached"}}',
            headers={"retry-after": "1"},
        ),
        Reply(text="after the wait"),
        Reply(text="half an answer that the network cuts " * 4, cut_stream=True),
        Reply(text="whole answer"),
        Reply(status=404, body='{"error": {"message": "The model `fake` does not exist"}}'),
    ]
    chat = launch.start(replies)
    t = chat.term
    t.line("bad key")
    t.wait("✗ error: the API key was refused (HTTP 401): Incorrect API key provided: sk-***")
    t.wait("/key sets a new key; /setup changes the provider")
    t.wait("! error")
    assert '{"error"' not in t.text()  # no raw JSON
    assert t.text().count("Incorrect API key") == 1  # and not printed twice
    t.line("too fast")
    t.wait("retry 1 in 1s: rate limit (HTTP 429): Rate limit reached")
    t.wait("after the wait")
    t.line("flaky network")
    t.wait("retry 1 in")
    t.wait("whole answer")
    assert "cannot reach the model server: stream ended before the response finished" in t.text()
    t.line("wrong model")
    t.wait("the model name was not accepted (HTTP 404)")
    t.wait("/model NAME sets another model")
    assert t.alive()
