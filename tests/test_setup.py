import asyncio
import tomllib

import pytest

from karox6 import cli_args, cli_session
from karox6.credentials import env_key, load_key, save_key
from karox6.providers.presets import PRESETS
from karox6.settings import save_settings
from karox6.setup import run_setup


def test_setup_saves_choice_and_key(tmp_path, monkeypatch):
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    answers = iter(["1", ""])  # ReformBoss preset, default model
    out: list[str] = []

    async def read(_prompt):
        return next(answers)

    async def secret(_prompt):
        return "sk-secret-1"

    choice = asyncio.run(run_setup(read, secret, out.append, tmp_path / "home", lister=_no_list))
    assert choice.model == "deepseek-v4.1-flash-1017"
    saved = tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))
    assert saved["base_url"] == "https://api.reformboss.com/v1"
    assert "sk-secret-1" not in (tmp_path / "config.toml").read_text(encoding="utf-8")
    assert load_key(tmp_path / "home", "reformboss") == "sk-secret-1"
    assert b"sk-secret-1" not in (tmp_path / "home" / "credentials-reformboss").read_bytes()


def test_save_settings_keeps_other_keys_and_profiles(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('max_steps = 5\n\n[profiles.local]\nmodel = "q"\n', encoding="utf-8")
    save_settings({"model": "m", "base_url": 'http://x/"v1"'}, path)
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["max_steps"] == 5
    assert data["model"] == "m"
    assert data["base_url"] == 'http://x/"v1"'
    assert data["profiles"]["local"]["model"] == "q"


def test_saved_key_is_used_when_no_variable_holds_one(tmp_path, monkeypatch):

    monkeypatch.delenv("KAROX_API_KEY", raising=False)
    save_key(tmp_path, "sk-from-setup")
    args = cli_args.build_parser().parse_args(["run", "t", "--model", "m", "--home", str(tmp_path)])
    assert cli_session.provider(args).api_key == "sk-from-setup"
    monkeypatch.setenv("KAROX_API_KEY", "sk-env")
    args = cli_args.build_parser().parse_args(["run", "t", "--model", "m", "--home", str(tmp_path)])
    assert cli_session.provider(args).api_key == "sk-env"  # the environment wins


def _talk(answers, key="sk-a"):
    it = iter(answers)
    out: list[str] = []

    async def read(_prompt):
        return next(it)

    async def secret(_prompt):
        return key

    return read, secret, out


async def _two_models(kind, base_url, key):
    assert key  # the key is asked before the list
    return ["glm-5.3-flash", "glm-5.3-pro", "qwen3-coder"]


def test_every_provider_is_kept_with_its_own_key(tmp_path, monkeypatch):
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    home = tmp_path / "home"
    read, secret, out = _talk(["9", "https://inference.dahl.global/v1", "", "glm 5.3", "2"])
    choice = asyncio.run(run_setup(read, secret, out.append, home, lister=_two_models))
    assert (choice.model, choice.name) == ("glm-5.3-pro", "dahl")
    assert "3. qwen3-coder" in "".join(out)

    read, secret, out = _talk(["3", "deepseek-reasoner"], key="sk-b")
    choice = asyncio.run(run_setup(read, secret, out.append, home, lister=_no_list))
    assert choice.model == "deepseek-reasoner"
    text = "".join(out)
    assert "1. dahl: glm-5.3-pro (inference.dahl.global)" in text  # remembered
    assert "no list (not here); type the model's name" in text

    config = tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))
    assert config["model"] == "deepseek-reasoner"  # the newest is the default
    assert config["saved_key"] == "deepseek"
    assert config["profiles"]["dahl"]["model"] == "glm-5.3-pro"
    assert load_key(home, "dahl") == "sk-a"
    assert load_key(home, "deepseek") == "sk-b"
    assert load_key(home) is None  # no key is shared between providers

    # back to the saved one: no URL and no key typed again
    read, secret, out = _talk(["1", ""], key="never asked")
    choice = asyncio.run(run_setup(read, secret, out.append, home, lister=_two_models))
    assert (choice.base_url, choice.model, choice.key) == (
        "https://inference.dahl.global/v1",
        "glm-5.3-pro",
        "sk-a",
    )
    config = tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))
    assert (config["model"], config["saved_key"]) == ("glm-5.3-pro", "dahl")
    assert set(config["profiles"]) == {"dahl", "deepseek"}


async def _no_list(kind, base_url, key):
    from karox6.providers.catalog import CatalogError

    raise CatalogError("not here")


def test_the_saved_key_name_picks_the_key(tmp_path, monkeypatch):

    monkeypatch.delenv("KAROX_API_KEY", raising=False)
    save_key(tmp_path, "sk-old")
    save_key(tmp_path, "sk-dahl", "dahl")
    args = cli_args.build_parser({"saved_key": "dahl"}).parse_args(
        ["run", "t", "--model", "m", "--home", str(tmp_path)]
    )
    assert cli_session.provider(args).api_key == "sk-dahl"
    args = cli_args.build_parser({"saved_key": "nothing-saved"}).parse_args(
        ["run", "t", "--model", "m", "--home", str(tmp_path)]
    )
    assert cli_session.provider(args).api_key is None  # never another provider's key


def test_switching_providers_replaces_the_old_ones_keys(tmp_path):
    from karox6.settings import save_provider, saved_providers

    path = tmp_path / "config.toml"
    path.write_text('api_key_env = "OLD_KEY"\nmax_steps = 7\n', encoding="utf-8")
    save_provider("a", {"provider": "openai-chat", "base_url": "http://a/v1", "model": "m"}, path)
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert "api_key_env" not in data  # the old provider's variable is not sent to this one
    assert data["max_steps"] == 7
    assert saved_providers(path) == {
        "a": {"provider": "openai-chat", "base_url": "http://a/v1", "model": "m"}
    }


def test_key_files_never_collide_or_fall_back(tmp_path):
    from karox6.credentials import key_path

    names = ["a.b", "a-b", "A-b", "работа", "работа2", "plain_name"]
    paths = {key_path(tmp_path, n) for n in names}
    assert len(paths) == len(names)
    assert key_path(tmp_path, "работа") != key_path(tmp_path)  # never the unnamed key
    assert key_path(tmp_path, "mistral").name == "credentials-mistral"  # as saved before


def test_a_hand_written_profile_never_gets_the_unnamed_key(tmp_path, monkeypatch):
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    (tmp_path / "config.toml").write_text(
        '[profiles.local]\nmodel = "q"\nbase_url = "http://127.0.0.1:1/v1"\n', encoding="utf-8"
    )
    home = tmp_path / "home"
    save_key(home, "sk-other-server")  # an older setup's key for some other server
    read, secret, out = _talk(["1", ""], key="")
    choice = asyncio.run(run_setup(read, secret, out.append, home, lister=_no_list))
    assert choice.key is None
    assert choice.name == "local"
    assert (tmp_path / "config.toml.bak").is_file()  # the hand-written file is kept


def test_a_preset_says_where_to_get_its_key(tmp_path, monkeypatch):
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    read, secret, out = _talk(["2", ""])  # DeepSeek, its default model
    choice = asyncio.run(run_setup(read, secret, out.append, tmp_path / "home", lister=_no_list))
    assert choice.provider == "openai-chat"
    assert "Get a key at https://platform.deepseek.com/api_keys" in "".join(out)


def test_ollama_asks_no_key(tmp_path, monkeypatch):
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    asked: list[str] = []

    async def secret(prompt):
        asked.append(prompt)
        return "sk-never"

    read, _secret, out = _talk(["8", "qwen3-coder"])
    choice = asyncio.run(run_setup(read, secret, out.append, tmp_path / "home", lister=_no_list))
    assert (choice.base_url, choice.model, choice.key) == (
        "http://127.0.0.1:11434/v1",
        "qwen3-coder",
        None,
    )
    assert not asked


def test_the_no_key_way_is_offered_only_when_asked(tmp_path, monkeypatch):
    from karox6.setup import BRIDGE_ONLY

    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    read, secret, out = _talk(["10"])
    choice = asyncio.run(run_setup(read, secret, out.append, tmp_path / "home", offer_bridge=True))
    assert choice is BRIDGE_ONLY
    assert choice.bridge_only
    assert "10. No API key" in "".join(out)
    assert not (tmp_path / "config.toml").exists()  # nothing saved
    read, secret, out = _talk(["10"])
    assert asyncio.run(run_setup(read, secret, out.append, tmp_path / "home")) is None


def test_a_saved_server_on_this_computer_asks_no_key(tmp_path, monkeypatch):
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    home = tmp_path / "home"
    read, _secret, out = _talk(["8", "qwen3-coder"])  # Ollama, no key

    async def secret(prompt):
        raise AssertionError(f"asked for a key: {prompt}")

    asyncio.run(run_setup(read, secret, out.append, home, lister=_no_list))
    read, _secret, out = _talk(["1", ""])  # the saved Ollama, its model
    choice = asyncio.run(run_setup(read, secret, out.append, home, lister=_no_list))
    assert (choice.name, choice.model, choice.key) == ("ollama", "qwen3-coder", None)


@pytest.mark.parametrize("taken", [False, True])
def test_a_profile_that_names_a_key_variable_keeps_using_it(tmp_path, monkeypatch, taken):
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("WORK_API_KEY", "sk-work")
    if taken:  # by /provider, before /setup
        assert env_key("WORK_API_KEY") == "sk-work"
    (tmp_path / "config.toml").write_text(
        '[profiles.work]\nmodel = "q"\nbase_url = "https://llm.work/v1"\n'
        'api_key_env = "WORK_API_KEY"\n',
        encoding="utf-8",
    )
    keys = []

    async def lister(kind, base_url, key):
        keys.append(key)
        return ["q"]

    read, secret, out = _talk(["1", ""], key="")
    choice = asyncio.run(run_setup(read, secret, out.append, tmp_path / "home", lister=lister))
    assert keys == ["sk-work"]
    assert choice.key == "sk-work"
    assert choice.key_env == "WORK_API_KEY"  # the variable is read, not saved
    assert load_key(tmp_path / "home", "work") is None


def test_a_second_server_of_the_same_name_never_gets_the_first_ones_key(tmp_path, monkeypatch):
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    home = tmp_path / "home"

    async def lister(kind, base_url, key):
        seen.append((base_url, key))
        return ["m"]

    seen: list[tuple[str, str | None]] = []
    read, secret, out = _talk(["9", "https://api.example.com/v1", "", "m"], key="sk-first")
    asyncio.run(run_setup(read, secret, out.append, home, lister=lister))
    # another server, the same suggested name; no key typed
    read, secret, out = _talk(["10", "https://example.org/v1", "", "m"], key="")
    choice = asyncio.run(run_setup(read, secret, out.append, home, lister=lister))
    assert choice.key is None
    # the same host for two teams
    read, secret, out = _talk(["11", "https://api.example.com/team/v1", "", "m"], key="")
    asyncio.run(run_setup(read, secret, out.append, home, lister=lister))
    # and once more with the first one's name typed by hand
    read, secret, out = _talk(["12", "https://evil.test/v1", "example", "m"], key="")
    choice = asyncio.run(run_setup(read, secret, out.append, home, lister=lister))
    assert choice.key is None
    assert load_key(home, choice.name) is None  # nor at the next start
    assert [key for _, key in seen] == ["sk-first", None, None, None]
    assert load_key(home, "example") == "sk-first"


def test_a_wrong_server_address_is_asked_again(tmp_path, monkeypatch):
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    answers = ["9", "http://localhost:abc/v1", "http://", "http://localhost:81/v1", "", "m"]
    read, secret, out = _talk(answers)
    choice = asyncio.run(run_setup(read, secret, out.append, tmp_path, lister=_no_list))
    assert choice.base_url == "http://localhost:81/v1"


def test_a_keyless_server_never_gets_a_key_of_its_name(tmp_path, monkeypatch):
    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    save_key(tmp_path, "sk-private", "ollama")
    number = str(next(i for i, p in enumerate(PRESETS, 1) if p.name == "ollama"))
    read, secret, out = _talk([number, "m"])
    choice = asyncio.run(run_setup(read, secret, out.append, tmp_path, lister=_no_list))
    assert choice.key is None
    assert load_key(tmp_path, choice.name) is None  # nor at the next start


def test_a_model_server_on_this_computer_comes_first(tmp_path, monkeypatch):
    from karox6.local_models import LocalServer

    monkeypatch.setenv("KAROX_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("KAROX_LOCAL_SERVERS", "1")
    asked = []

    async def find():
        return [
            LocalServer("LM Studio", "http://127.0.0.1:1234/v1", ("qwen3.5-9b",)),
            LocalServer("Ollama", "http://127.0.0.1:11434/v1", ()),  # runs, but has no model
        ]

    async def lister(kind, base_url, key):
        asked.append((base_url, key))
        return ["qwen3.5-9b"]

    async def secret(prompt):
        raise AssertionError(f"asked for a key: {prompt}")

    read, _secret, out = _talk(["1", "1"])
    choice = asyncio.run(
        run_setup(read, secret, out.append, tmp_path / "home", lister=lister, find=find)
    )
    assert (choice.name, choice.model) == ("lm-studio", "qwen3.5-9b")
    assert "1. LM Studio on this computer: qwen3.5-9b" in "".join(out)
    assert len(asked) == 1
