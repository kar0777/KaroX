"""fint: choosing the second model, on the command line and in the chat."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
from tests.chat_kit import chat
from tests.fake_model import FakeModel, Reply
from tests.scripted import Turn

from karox6.core.config import SessionConfig
from karox6.credentials import env_key
from karox6.providers import make_provider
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
base_url = "https://first.example/v1/"
model = "big"

[profiles.bare]
model = "claude-opus-5-6"
api_key_env = "FINT_TEST_KEY"

[profiles.twin]
provider = "anthropic"
model = "claude-opus-5-6"
api_key_env = "FINT_TEST_KEY"

[profiles.odd]
provider = "pigeon"
model = "m"
"""


@pytest.fixture
def choose(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(PROFILES)
    monkeypatch.setenv("KAROX_CONFIG", str(path))
    config = SessionConfig(model="small", workspace=tmp_path, home=tmp_path)
    first = make_provider("openai-chat", base_url="https://first.example/v1", api_key="k1")
    return lambda what: second_model(what, config, first)


def test_a_saved_provider(choose):
    by = choose("strong")
    assert (by.model, by.effort, by.price.output) == ("claude-opus-5-6", "high", 20)
    assert by.provider.base_url == "https://strong.example"
    assert by.provider.api_key != "k1"  # never the key of another server


def test_a_model_of_a_saved_provider(choose):
    by = choose("strong/claude-sonnet-5-6")
    assert by.model == "claude-sonnet-5-6"
    assert by.price is None  # the profile's price is that of another model
    assert choose("strong/claude-opus-5-6").price.output == 20


def test_another_model_of_the_provider_in_use(choose):
    by = choose("zai-org/GLM-big")
    assert (by.provider, by.model, by.price) == (None, "zai-org/GLM-big", None)


def test_the_same_server_has_the_same_key(choose):
    assert choose("same").provider.api_key == "k1"


def test_a_claude_profile_without_a_provider_goes_to_anthropic(choose, monkeypatch):
    monkeypatch.setenv("FINT_TEST_KEY", "k-ant")
    by = choose("bare")
    assert by.provider.name == "anthropic"
    assert "anthropic.com" in by.provider.base_url
    assert by.provider.api_key == "k-ant"
    assert "FINT_TEST_KEY" not in os.environ  # the agent's commands inherit it


def test_two_models_with_one_key_variable(choose, monkeypatch):
    monkeypatch.setenv("FINT_TEST_KEY", "k-ant")
    assert env_key("FINT_TEST_KEY") == "k-ant"  # the first model took it
    assert choose("twin").provider.api_key == "k-ant"


@pytest.mark.parametrize("what", ["off", "OFF", "none", ""])
def test_off(choose, what):
    assert choose(what) is None


def test_a_provider_that_does_not_exist(choose):
    with pytest.raises(ValueError, match="pigeon"):
        choose("odd")


def test_a_choice_that_cannot_be_used_ends_nothing(tmp_path, choose):
    lines = ["/fint big", "/fint odd", "/fint", "hello"]
    app, provider, term, _ = chat(tmp_path, [Turn(text="hi")], lines)
    assert "fint: odd cannot be used" in term.text
    assert "is taken as a model of" in term.text
    assert app.session.review.by.model == "big"
    assert len(provider.requests) == 1


def test_another_provider_has_not_that_model(tmp_path, choose):
    app, _, term, _ = chat(tmp_path, [], ["/fint big", "/provider strong", "/fint"])
    assert "fint is off: big was a model of the provider before" in term.text
    assert app.session.review.by is None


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


def add_profiles(tmp_path, general, profiles):
    (tmp_path / "config.toml").write_text(general + PROFILES + profiles)


def test_a_profile_without_an_address_goes_where_the_others_go(tmp_path, choose, monkeypatch):
    plain = (
        '[profiles.plain]\nmodel = "m"\n[profiles.chat]\nprovider = "openai-chat"\nmodel = "m"\n'
    )
    add_profiles(tmp_path, 'base_url = "https://gateway.example/v1"\nmodel = "x"\n', plain)
    for name in ("plain", "chat"):
        assert choose(name).provider.base_url == "https://gateway.example/v1"
    assert "anthropic.com" in choose("twin").provider.base_url  # it speaks another protocol
    monkeypatch.setenv("KAROX_BASE_URL", "https://other.example/v1")
    for name in ("plain", "chat"):
        assert choose(name).provider.base_url == "https://other.example/v1"


def test_karox_local_keeps_the_key_for_the_second_model(choose, monkeypatch):
    from karox6 import cli, local_models

    monkeypatch.setenv("FINT_TEST_KEY", "k-local")
    server = local_models.LocalServer("Ollama", "http://127.0.0.1:1/v1", ("m",))
    monkeypatch.setattr(local_models, "choose", lambda *_: (server, "m"))
    _, settings = cli._local(["local"], {"model": "x", "api_key_env": "FINT_TEST_KEY"})
    assert settings["api_key_env"] == ""  # not for the local server
    assert "FINT_TEST_KEY" not in os.environ
    assert choose("bare").provider.api_key == "k-local"


def test_a_key_typed_later_is_for_the_same_server_only(tmp_path, choose):
    app, _, _, _ = chat(tmp_path, [], ["/fint strong"])
    app.provider = make_provider("openai-chat", base_url="https://first.example/v1", api_key="old")
    app.fint.key_changed("old", "new")
    assert app.fint.by.provider.api_key != "new"
    app.fint.choose("same")
    app.fint.key_changed("old", "new")
    assert app.fint.by.provider.api_key == "new"


def test_the_same_server_without_its_address_keeps_the_second_model(tmp_path, choose):
    openai = '[profiles.openai]\nprovider = "openai-chat"\nmodel = "m"\n'
    add_profiles(tmp_path, "", openai)
    app, _, term, _ = chat(tmp_path, [], ["/provider openai", "/fint big", "/provider openai"])
    assert "fint is off" not in term.text
    assert app.session.review.by.model == "big"
