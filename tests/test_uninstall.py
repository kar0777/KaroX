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


def _fake_home(tmp_path):
    home = tmp_path / "me"
    (home / ".local" / "bin").mkdir(parents=True)
    no_ps = tmp_path / "no-ps" / "ps"  # the script stops every KaroX it sees: here it sees none
    no_ps.parent.mkdir()
    no_ps.write_text("#!/bin/sh\n", encoding="utf-8")
    no_ps.chmod(0o755)
    return home


@pytest.mark.skipif(sys.platform == "win32", reason="the script for macOS and Linux")
def test_the_shell_script_takes_a_path_with_spaces_as_one_path(tmp_path):
    home = _fake_home(tmp_path)
    venv = tmp_path / "my tools" / "karox venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("", encoding="utf-8")
    beside = tmp_path / "my"  # what the first half of the path names
    beside.mkdir()
    launcher = home / ".local" / "bin" / "karox"
    launcher.write_text(f"#!{venv}/bin/python3\n", encoding="utf-8")
    env = {
        "HOME": str(home),
        "PATH": f"{tmp_path / 'no-ps'}:/usr/bin:/bin",
        "KAROX_UNINSTALL_YES": "1",
    }
    done = subprocess.run(
        ["sh", str(ROOT / "uninstall.sh")],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert beside.exists()
    assert not venv.exists()
    assert not launcher.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="the script for macOS and Linux")
def test_the_shell_script_never_deletes_the_home_folder(tmp_path):
    home = _fake_home(tmp_path)
    (home / "karox6-venv").mkdir()
    (home / "karox6-venv" / "pyvenv.cfg").write_text("", encoding="utf-8")
    for data in (home, tmp_path):
        env = {
            "HOME": str(home),
            "PATH": f"{tmp_path / 'no-ps'}:/usr/bin:/bin",
            "KAROX_HOME": str(data),
            "KAROX_UNINSTALL_YES": "1",
        }
        done = subprocess.run(
            ["sh", str(ROOT / "uninstall.sh")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert "that folder stays" in done.stdout
        assert (home / ".local" / "bin").is_dir()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell")
def test_the_windows_script_takes_brackets_in_a_path_as_they_are(tmp_path):
    # Only the statements that delete run here: the whole script looks for running KaroX.
    script = (ROOT / "uninstall.ps1").read_text(encoding="ascii")
    lines = [line for line in script.splitlines() if "Remove-Item" in line and "$mark" not in line]
    assert len(lines) == 3
    for name, line in zip(("venv", "exe", "data"), lines, strict=True):
        base = tmp_path / name
        for folder in ("1", "2", "[12]"):
            (base / folder).mkdir(parents=True)
        command = f"function Done($t) {{ }}; $failed = @(); ${name} = '{base / '[12]'}'; {line}"
        subprocess.run(["powershell", "-NoProfile", "-Command", command], check=True)
        assert sorted(p.name for p in base.iterdir()) == ["1", "2"]
