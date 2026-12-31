import pytest

from karox6 import cli, cli_args
from karox6.settings import SettingsError, load_settings, requested_profile

CONFIG = """
model = "base-model"
base_url = "https://example.test/v1"
api_key_env = "MY_KEY"
context_window = 64000
subagents = true

[profiles.local]
model = "local-model"
base_url = "http://127.0.0.1:11434/v1"
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("KAROX_HOME", str(tmp_path))
    for env in ("KAROX_MODEL", "KAROX_PROVIDER", "KAROX_BASE_URL", "KAROX_CONFIG"):
        monkeypatch.delenv(env, raising=False)
    return tmp_path


def parse(argv):
    settings = load_settings(requested_profile(argv))
    return cli_args.build_parser(settings).parse_args(argv)


def test_defaults_from_file(home):
    (home / "config.toml").write_text(CONFIG)
    args = parse(["run", "task"])
    assert args.model == "base-model"
    assert args.base_url == "https://example.test/v1"
    assert args.api_key_env == "MY_KEY"
    assert args.context_window == 64000
    assert args.subagents is True
    assert args.provider is None  # not in the file: main() picks it from the model


def test_flag_and_env_beat_file(home, monkeypatch):
    (home / "config.toml").write_text(CONFIG)
    assert parse(["chat", "--model", "flag-model"]).model == "flag-model"
    monkeypatch.setenv("KAROX_MODEL", "env-model")
    args = parse(["chat"])
    assert args.model == "env-model"
    assert args.base_url == "https://example.test/v1"


def test_profile_overlay(home):
    (home / "config.toml").write_text(CONFIG)
    args = parse(["mcp", "--profile", "local"])
    assert args.model == "local-model"
    assert args.base_url == "http://127.0.0.1:11434/v1"
    assert args.api_key_env == "MY_KEY"  # inherited from the top level
    assert parse(["run", "--profile=local", "x"]).model == "local-model"


def test_no_file_is_fine(home):
    assert load_settings() == {}
    assert parse(["run", "x"]).model is None


@pytest.mark.parametrize(
    ("text", "profile", "message"),
    [
        ('modle = "x"\n', None, "unknown setting modle"),
        ("context_window = 'big'\n", None, "must be int"),
        ("subagents = 1\n", None, "must be bool"),
        ("model = \n", None, "cannot read"),
        ('model = "x"\n', "nope", "no [profiles.nope]"),
    ],
)
def test_errors(home, text, profile, message):
    (home / "config.toml").write_text(text)
    with pytest.raises(SettingsError, match=message.replace("[", r"\[")):
        load_settings(profile)


def test_cli_reports_bad_config(home, capsys):
    (home / "config.toml").write_text('modle = "x"\n')
    assert cli.main(["run", "x"]) == 2
    assert "unknown setting modle" in capsys.readouterr().err


def test_saved_profiles_with_non_bare_names_stay_valid_toml(tmp_path):
    from karox6.settings import save_settings

    path = tmp_path / "config.toml"
    profiles = {"работа": {"model": "m1"}, "my.profile": {"model": "m2"}, "plain": {"model": "m3"}}
    save_settings({"model": "base", "profiles": profiles}, path)
    save_settings({"provider": "openai-chat"}, path)  # re-reads the file it wrote
    assert load_settings("работа", path)["model"] == "m1"
    assert load_settings("my.profile", path)["model"] == "m2"
    assert "[profiles.plain]" in path.read_text(encoding="utf-8")


def test_effort_lists_are_tied_to_models_and_profiles(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(
        """model = "base-model"
efforts = ["low", "high"]

[models."deepseek-*"]
efforts = ["low", "medium", "high", "xhigh"]

[profiles.local]
model = "local-model"
efforts = ["medium", "high"]
"""
    )
    base = load_settings(path=path)
    assert base["efforts"] == ("low", "high")
    assert base["model_efforts"]["base-model"] == ("low", "high")
    assert base["model_efforts"]["deepseek-*"] == ("low", "medium", "high", "xhigh")
    local = load_settings("local", path)
    assert local["model_efforts"]["local-model"] == ("medium", "high")


def test_effort_setting_requires_a_model_and_valid_names(tmp_path):
    path = tmp_path / "config.toml"
    for text, message in (
        ('efforts = ["low"]\n', "needs a model"),
        ('model = "m"\nefforts = "low"\n', "must be list"),
        ('model = "m"\nefforts = []\n', "at least one"),
        ('[models.m]\nother = ["low"]\n', "unknown setting models.m.other"),
    ):
        path.write_text(text)
        with pytest.raises(SettingsError, match=message):
            load_settings(path=path)


def test_model_effort_tables_survive_saving_a_provider(tmp_path):
    from karox6.settings import save_settings

    path = tmp_path / "config.toml"
    save_settings(
        {
            "model": "base",
            "models": {"deepseek-*": {"efforts": ["low", "high"]}},
            "profiles": {"local": {"model": "m"}},
        },
        path,
    )
    save_settings({"provider": "openai-chat"}, path)
    text = path.read_text(encoding="utf-8")
    assert '[models."deepseek-*"]' in text
    assert 'efforts = ["low", "high"]' in text
    assert load_settings(path=path)["model_efforts"]["deepseek-*"] == ("low", "high")


def test_files_written_with_a_byte_order_mark(tmp_path):
    """Windows PowerShell 5 (`Out-File -Encoding utf8`) and older editors put one there."""
    from karox6.hooks import load
    from karox6.mcp.client import configured_servers
    from karox6.settings import load_settings

    def put(name, text):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8-sig")
        return path

    assert load_settings(path=put("config.toml", 'model = "m"\n')) == {"model": "m"}
    assert configured_servers(put("mcp.json", '{"mcpServers": {"a": {"url": "x"}}}'))
    hook = '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "x"}]}]}}'
    put("hooks.json", hook)
    assert len(load(tmp_path)) == 1
