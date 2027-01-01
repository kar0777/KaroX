"""`karox local`: a model on this computer, found or downloaded."""

import argparse
import asyncio
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from karox6 import cli, cli_session, local_models
from karox6.addresses import ollama_address, own_server
from karox6.chat_start import ChatStart
from karox6.credentials import save_key
from karox6.local_models import LocalServer, choose, find_servers, pull, suggestion
from karox6.providers import make_provider
from karox6.providers.local import LocalProvider
from karox6.settings import load_settings, saved_providers
from karox6.setup import Choice

OLLAMA = "http://127.0.0.1:11434/v1"


def servers(monkeypatch, *found):
    async def find():
        return list(found)

    monkeypatch.setattr(local_models, "find_servers", find)


def talk(*answers):
    said, left = [], list(answers)
    return said, (lambda question: said.append(question) or left.pop(0)), said.append


def test_the_only_model_is_taken_without_a_question(monkeypatch):
    server = LocalServer("LM Studio", "http://127.0.0.1:1234/v1", ("qwen",))
    servers(monkeypatch, server)
    said, ask, write = talk()
    assert choose(None, ask, write) == (server, "qwen")
    assert said == []


def test_several_models_are_a_list_and_a_name_needs_none(monkeypatch):
    ollama = LocalServer("Ollama", OLLAMA, ("a:4b", "b:latest"))
    other = LocalServer("vLLM", "http://127.0.0.1:8000/v1", ("c",))
    servers(monkeypatch, ollama, other)
    assert choose(None, *talk("3")[1:]) == (other, "c")
    assert choose(None, *talk("")[1:]) == (ollama, "a:4b")
    assert choose("b", *talk()[1:]) == (ollama, "b:latest")
    said, ask, write = talk("n")
    assert choose(None, ask, write) is None
    assert "karox local MODEL" in said[-1]


def test_an_empty_ollama_offers_a_model_that_fits(monkeypatch):
    ollama = LocalServer("Ollama", OLLAMA, ())
    servers(monkeypatch, ollama)
    monkeypatch.setattr(local_models, "memory_bytes", lambda: 8_600_000_000)
    pulled = []
    monkeypatch.setattr(local_models, "pull", lambda s, model, w: pulled.append(model))
    said, ask, write = talk("")
    assert choose(None, ask, write) == (ollama, "qwen3.5:9b")
    assert "6.6 GB" in "".join(said)
    assert "karox local qwen3.5:4b" in "".join(said)
    said, ask, write = talk("n")
    assert choose(None, ask, write) is None
    assert "ollama pull qwen3.5:9b" in said[-1]
    assert pulled == ["qwen3.5:9b"]


def test_a_failed_download_and_no_server_say_what_to_do(monkeypatch):
    servers(monkeypatch, LocalServer("Ollama", OLLAMA, ()))

    def broken(*_):
        raise OSError("disk full")

    monkeypatch.setattr(local_models, "pull", broken)
    said, ask, write = talk("y")
    assert choose("x:1b", ask, write) is None
    assert "disk full" in said[-1]
    servers(monkeypatch)
    for installed, advice in ((None, "ollama.com/download"), ("/bin/ollama", "ollama serve")):
        monkeypatch.setattr(local_models.shutil, "which", lambda _name, found=installed: found)
        said, ask, write = talk()
        assert choose(None, ask, write) is None
        assert advice in said[0]


def test_a_server_that_still_loads_its_model_is_waited_for(monkeypatch):
    """It said "No model server is running" to someone who had just started llama.cpp."""
    url = "http://127.0.0.1:8080/v1"
    ready = LocalServer("llama.cpp", url, ("glimmer",))
    empty = LocalServer("Ollama", OLLAMA, ())
    answers = [[empty, LocalServer("llama.cpp", url, (), loading=True)]] * 2 + [[empty, ready]]

    async def find():
        return answers.pop(0)

    monkeypatch.setattr(local_models, "find_servers", find)
    monkeypatch.setattr(local_models.time, "sleep", lambda s: None)
    said, ask, write = talk()
    assert choose(None, ask, write) == (ready, "glimmer")
    assert len(said) == 1
    assert "still loading" in said[0]


def test_the_suggestion_grows_with_the_memory():
    names = [suggestion(gb * 1_000_000_000)[1] for gb in (4, 8, 16, 48)]
    assert names == ["qwen3.5:4b", "qwen3.5:9b", "qwen3.5:9b", "qwen4:35b-a3b"]
    assert local_models.memory_bytes() > 500_000_000


@pytest.fixture
def server():
    class Pages(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body):
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if getattr(self.server, "loading", False):
                self.send_response(503)
                self.end_headers()
                self.wfile.write(b'{"error":{"message":"Loading model","code":503}}')
                return
            self._send(b'{"object": "list", "data": [{"id": "m:4b"}, {"id": "nomic-embed"}]}')

        def do_POST(self):
            wanted = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["model"]
            steps = [{"status": "pulling"}, {"total": 200, "completed": 100}]
            if wanted == "page":
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"404 page not found")
                return
            ends = {"nope": {"error": "no such model"}, "half": {"status": "pulling"}}
            steps.append(ends.get(wanted, {"status": "success"}))
            self._send("\n".join(json.dumps(s) + "\n" for s in steps).encode())

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Pages)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()


def test_llama_cpp_says_that_it_loads(server, monkeypatch):
    monkeypatch.setattr(ThreadingHTTPServer, "loading", True, raising=False)
    found = asyncio.run(find_servers((("llama.cpp", server),)))
    assert [(s.models, s.loading) for s in found] == [((), True)]


def test_a_running_server_is_found_and_a_model_is_downloaded(server, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")  # a proxy or VPN is not for it
    found = asyncio.run(find_servers((("Ollama", server), ("LM Studio", 9))))
    assert [(s.name, s.models) for s in found] == [("Ollama", ("m:4b",))]
    said = []
    pull(found[0], "m:4b", said.append)
    assert " 50%" in said[0]
    with pytest.raises(ValueError, match="no such model"):
        pull(found[0], "nope", said.append)
    with pytest.raises(OSError, match="stopped before"):
        pull(found[0], "half", said.append)
    with pytest.raises(OSError, match="page not found"):
        pull(found[0], "page", said.append)
    for url, proxied in ((found[0].base_url, False), ("https://api.example.com/v1", True)):
        client = make_provider("openai-chat", base_url=url, api_key=None)._http()
        assert client.trust_env is proxied


def test_the_command_starts_the_usual_ones_with_that_model(monkeypatch, tmp_path):
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("KAROX_HOME", str(tmp_path / "home"))
    chosen = (LocalServer("Ollama", OLLAMA, ("m:4b",)), "m:4b")
    wanted = []
    monkeypatch.setattr(local_models, "choose", lambda name, *a: wanted.append(name) or chosen)
    seen = []
    monkeypatch.setattr(cli, "_run", lambda args, parser: seen.append(args) or 0)
    monkeypatch.setattr(cli, "chat", lambda args, parser: seen.append(args) or 0)
    assert cli.main(["local", "run", "fix it"]) == 0
    assert (seen[0].task, seen[0].model, seen[0].base_url) == (["fix it"], "m:4b", OLLAMA)
    assert load_settings()["model"] == "m:4b"  # the first start: also the default from now on
    assert "ollama" in saved_providers()
    assert cli.main(["local", "m:4b", "--max-steps", "3"]) == 0
    assert (seen[1].command, seen[1].max_steps) == ("chat", 3)
    assert cli.main(["local", "run", "-m", "m:4b", "fix it"]) == 0
    assert wanted == [None, "m:4b", "m:4b"]


def test_ctrl_c_at_a_question_is_no_traceback(monkeypatch, tmp_path):
    monkeypatch.setenv("KAROX_HOME", str(tmp_path))

    def stop(*_):
        raise KeyboardInterrupt

    monkeypatch.setattr(local_models, "choose", stop)
    assert cli.main(["local"]) == 130


def test_the_key_of_the_usual_provider_does_not_go_to_the_local_server(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("KAROX_HOME", str(home))
    lines = 'model = "gpt"\nbase_url = "https://api.openai.com/v1"\nsaved_key = "openai"\n'
    limits = "context_window = 200000\nprice_input = 2.0\nmax_cost = 1.0\n"
    (home / "config.toml").write_text(lines + limits + 'api_key_env = "SECRET"\n')
    save_key(home, "sk-unnamed")
    monkeypatch.setenv("SECRET", "sk-secret")
    monkeypatch.setenv("KAROX_API_KEY", "sk-karox")
    chosen = (LocalServer("Ollama", OLLAMA, ("m",)), "m")
    monkeypatch.setattr(local_models, "choose", lambda *a: chosen)
    seen = []
    monkeypatch.setattr(cli, "chat", lambda args, parser: seen.append(args) or 0)
    assert cli.main(["local"]) == 0
    assert cli_session.provider(seen[0]).api_key is None
    # Nor are its window, prices and cost limit those of this computer's model.
    assert (seen[0].context_window, seen[0].price_input, seen[0].max_cost) == (None, None, None)
    assert not {"SECRET", "KAROX_API_KEY"} & set(os.environ)  # nor do the agent's commands see it
    assert load_settings()["model"] == "gpt"  # the user's default stays


OWN = ("http://192.168.1.50:11434/v1", "http://gpu-box:8000/v1", "https://gpu.example.org/o/v1")


@pytest.mark.parametrize("url", [OLLAMA, *OWN])
def test_a_server_chosen_in_the_setup_gets_no_key_of_another(monkeypatch, url):
    monkeypatch.setenv("OLLAMA_HOST", "https://gpu.example.org/o")
    monkeypatch.setenv("KAROX_API_KEY", "sk-karox")
    args = argparse.Namespace(api_key_env="KAROX_API_KEY")
    start = SimpleNamespace(args=args, app=None, stashed_key="sk-karox")
    ChatStart.adopt(start, Choice("openai-chat", url, "m", None))
    assert args.api_key_env is None
    assert "KAROX_API_KEY" not in os.environ


@pytest.mark.parametrize(
    ("value", "address"),
    [
        ("", "http://127.0.0.1:11434"),
        ("0.0.0.0", "http://127.0.0.1:11434"),
        (":11500", "http://127.0.0.1:11500"),
        ("gpu-box:11500", "http://gpu-box:11500"),
        ("http://gpu-box", "http://gpu-box:80"),
        ("https://gpu.example.org/", "https://gpu.example.org:443"),
        ("https://example.org/ollama/", "https://example.org:443/ollama"),
        ("http://localhost:11500/v1", "http://localhost:11500"),
        ("[::1", "http://127.0.0.1:11434"),
        ("[::1]:11500", "http://[::1]:11500"),
        ("host:port", "http://127.0.0.1:11434"),
    ],
)
def test_ollama_is_where_its_own_variable_says(monkeypatch, value, address):
    monkeypatch.setenv("OLLAMA_HOST", value)
    assert ollama_address() == address
    provider = make_provider("openai-chat", base_url=address + "/v1", api_key=None)
    assert isinstance(provider, LocalProvider)
    if value.startswith("http"):
        assert own_server(value.rstrip("/").removesuffix("/v1") + "/v1/")
