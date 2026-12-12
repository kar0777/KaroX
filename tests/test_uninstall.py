import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from karox6 import cli, uninstall

ROOT = Path(__file__).resolve().parents[1]


def test_copy_script_comes_from_the_repository_root_in_a_checkout():
    copied = uninstall.copy_script()
    try:
        assert copied.name == uninstall.script_name()
        assert copied.read_bytes() == (ROOT / uninstall.script_name()).read_bytes()
    finally:
        shutil.rmtree(copied.parent)


def test_windows_command_waits_for_karox(monkeypatch):
    monkeypatch.setattr(uninstall.sys, "platform", "win32")
    # shutil.which takes Windows-only paths under a faked win32 on Linux and macOS
    monkeypatch.setattr(uninstall.shutil, "which", lambda _name: None)
    argv = uninstall.command(Path("u.ps1"), yes=True, keep_data=True, wait_pid=42)
    assert argv[1:] == [
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        "u.ps1",
        "-WaitPid",
        "42",
        "-Yes",
        "-KeepData",
    ]


def test_posix_command(monkeypatch):
    monkeypatch.setattr(uninstall.sys, "platform", "linux")
    assert uninstall.command(Path("u.sh"), yes=False, keep_data=False, wait_pid=1) == [
        "sh",
        "u.sh",
    ]


def test_cli_hands_over_to_the_script(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(uninstall, "launch", lambda **kw: calls.append(kw) or 0)
    assert cli.main(["uninstall", "--keep-data"]) == 0
    assert calls == [{"yes": False, "keep_data": True}]
    assert "uninstaller" in capsys.readouterr().out


def test_cli_reports_a_failure(monkeypatch, capsys):
    def boom(**kw):
        raise uninstall.UninstallError("no script")

    monkeypatch.setattr(uninstall, "launch", boom)
    assert cli.main(["uninstall", "--yes"]) == 1
    assert "no script" in capsys.readouterr().err


@pytest.mark.skipif(shutil.which("sh") is None, reason="needs sh")
@pytest.mark.parametrize("name", ["install.sh", "uninstall.sh"])
def test_shell_scripts_parse(name):
    done = subprocess.run(
        ["sh", "-n", str(ROOT / name)], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
@pytest.mark.parametrize("name", ["install.ps1", "uninstall.ps1"])
def test_powershell_scripts_parse_and_are_ascii(name):
    path = ROOT / name
    assert all(b < 128 for b in path.read_bytes()), "PowerShell 5.1 reads BOM-less files as ANSI"
    check = (
        "$e = $null; [System.Management.Automation.Language.Parser]::ParseFile("
        f"'{path}', [ref]$null, [ref]$e) | Out-Null; $e.Count"
    )
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", check],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.stdout.strip() == "0", done.stdout + done.stderr


def test_a_broken_config_does_not_block_the_way_out(monkeypatch, tmp_path, capsys):
    (tmp_path / "config.toml").write_text("x\n", encoding="utf-8")
    monkeypatch.setenv("KAROX_HOME", str(tmp_path))
    calls = []
    monkeypatch.setattr(uninstall, "launch", lambda **kw: calls.append(kw) or 0)
    assert cli.main(["uninstall", "--yes"]) == 0
    assert calls == [{"yes": True, "keep_data": False}]
    assert "going on without the config file" in capsys.readouterr().err
    with pytest.raises(SystemExit) as done:
        cli.main(["--version"])
    assert done.value.code == 0
    assert cli.main(["run", "hi"]) == 2
    assert "karox uninstall" in capsys.readouterr().err


def test_a_utf16_config_does_not_block_the_way_out(monkeypatch, tmp_path, capsys):
    # Windows PowerShell 5 writes UTF-16 with `>` or Out-File.
    (tmp_path / "config.toml").write_text('model = "m"\n', encoding="utf-16")
    monkeypatch.setenv("KAROX_HOME", str(tmp_path))
    with pytest.raises(SystemExit) as done:
        cli.main(["--version"])
    assert done.value.code == 0
    assert cli.main(["run", "hi"]) == 2
    assert "karox uninstall" in capsys.readouterr().err
