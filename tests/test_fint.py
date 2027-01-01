"""fint: choosing the second model, on the command line and in the chat."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest
from tests.chat_kit import chat
from tests.fake_model import FakeModel, Reply
from tests.scripted import Turn

from karox6.core.config import SessionConfig
from karox6.second_model import second_model

PROFILES = """
[profiles.strong]
provider = "anthropic"
base_url = "https://strong.example"
model = "claude-opus-5-6"
price_input = 4
price_output = 20
reasoning_effort = "high"

[profiles.same]
base_url = "https://first.example/v1"
model = "big"
"""


class First:
    base_url = "https://first.example/v1"
    api_key = "k1"


@pytest.fixture
def choose(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(PROFILES)
    monkeypatch.setenv("KAROX_CONFIG", str(path))
    config = SessionConfig(model="small", workspace=tmp_path, home=tmp_path)
    return lambda what: second_model(what, config, First())


def test_a_saved_provider(choose):
    by = choose("strong")
    assert (by.model, by.effort, by.price.output) == ("claude-opus-5-6", "high", 20)
    assert by.provider.base_url == "https://strong.example"
    assert by.provider.api_key != "k1"  # never the key of another server


def test_a_model_of_a_saved_provider(choose):
    assert choose("strong/claude-sonnet-5-6").model == "claude-sonnet-5-6"


def test_another_model_of_the_provider_in_use(choose):
    by = choose("zai-org/GLM-big")
    assert (by.provider, by.model, by.price) == (None, "zai-org/GLM-big", None)


def test_the_same_server_has_the_same_key(choose):
    assert choose("same").provider.api_key == "k1"


def test_in_the_chat(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("one\n")
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
        who = ["-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", *who, *args], cwd=ws, check=True)
    turns = [
        Turn(calls=[("write", {"file_path": "a.txt", "content": "two\n"})]),
        Turn(text="done"),
        Turn(text=json.dumps({"faults": []})),  # the same provider, asked as the second model
        Turn(calls=[("write", {"file_path": "a.txt", "content": "three\n"})]),
        Turn(text="again"),
    ]
    lines = ["/fint", "/fint big", "two", "/new", "/fint", "/fint off", "three"]
    app, provider, term, _ = chat(tmp_path, turns, lines)
    assert [r.model for r in provider.requests] == ["test", "test", "big", "test", "test"]
    assert "fint: off" in term.text
    assert term.text.count("fint: big reads each finished change") == 2  # it outlives /new
    assert "big found no fault" in term.text
    assert app.session.review.by is None


def test_from_the_command_line(tmp_path):
    (tmp_path / "a.txt").write_text("one\n")
    for args in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
        who = ["-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", *who, *args], cwd=tmp_path, check=True)
    write = {"file_path": "a.txt", "content": "two\n"}
    with FakeModel([Reply(calls=[("write", write)]), Reply(text="done")]) as model:
        model.add(Reply(text='{"faults": ["a.txt says two"]}'), Reply(text="it should"))
        command = ["run", "--fint", "big", "-m", "small", "--base-url", model.url, "--json", "go"]
        done = subprocess.run(
            [sys.executable, "-m", "karox6", *command],
            cwd=tmp_path,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
    events = [json.loads(line) for line in done.stdout.splitlines()]
    assert events[-1]["final_text"] == "it should", done.stderr
    assert any("a.txt says two" in e.get("text", "") for e in events if e["type"] == "notice")
