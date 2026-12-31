"""PowerShell commands that need a question, and harmless ones."""

from __future__ import annotations

import pytest
from tests.danger_kit import CWD, HOME

from karox6.tools.danger import check_command


@pytest.mark.parametrize(
    ("command", "rule"),
    [
        *[
            (f"{cmd} {target} -Recurse", "powershell.remove-item-root-or-home")
            for cmd in ("Remove-Item", "rm", "del", "rd", "rmdir", "ri")
            for target in ("C:/", "$HOME", "~", "$env:USERPROFILE", "C:/Windows", "C:/Users")
        ],
        ("Remove-Item ../other -Recurse -Force", "powershell.remove-item-outside-cwd"),
        ("rm -r -fo C:/work/data", "powershell.remove-item-outside-cwd"),
        ('cmd /c "rd /s /q C:\\work\\data"', "cmd.recursive-delete-outside-cwd"),
        ("Remove-Item .git", "powershell.remove-item-git-metadata"),
        ("Remove-Item ./x/.git -Force", "powershell.remove-item-git-metadata"),
        *[
            (f"Remove-Item {target} -Recurse", "powershell.remove-item-cwd-self")
            for target in (".", "*", ".\\*", "/work/project")
        ],
    ],
)
def test_powershell(command: str, rule: str) -> None:
    result = check_command(command, shell="pwsh", cwd=CWD, workspace=CWD, home=HOME)
    assert result is not None
    assert result.rule == rule


def test_powershell_subexpression() -> None:
    result = check_command(
        'Write-Output "$(Remove-Item C:/ -Recurse)"',
        shell="pwsh",
        cwd=CWD,
        workspace=CWD,
        home=HOME,
    )
    assert result is not None
    assert result.rule == "powershell.remove-item-root-or-home"


def test_powershell_safe() -> None:
    assert (
        check_command(
            r"Remove-Item .\build -Recurse -Force", shell="pwsh", cwd=CWD, workspace=CWD, home=HOME
        )
        is None
    )


@pytest.mark.parametrize(
    ("command", "rule"),
    [
        (r'echo "quote \"" && rm -rf /', "rm.recursive-force-root-or-home"),
        (r"echo \" && rm -rf / \"", "rm.recursive-force-root-or-home"),
        (r'echo "\\" && rm -rf /', "rm.recursive-force-root-or-home"),
        (r'bash -c "rm -rf \"/\""', "rm.recursive-force-root-or-home"),
        ('bash -c "echo x" > /dev/sda', "redirect.block-device"),
        ('eval "echo x" > /dev/nvme0n1', "redirect.block-device"),
    ],
)
def test_escaped_quotes_and_inner_commands_hide_nothing(command: str, rule: str) -> None:
    result = check_command(command, cwd=CWD, workspace=CWD, home=HOME)
    assert result is not None
    assert result.rule == rule


def test_escaped_quotes_end_no_string() -> None:
    command = r'python -c "s = \"x; rm -rf /\"; print(s)"'
    assert check_command(command, cwd=CWD, workspace=CWD, home=HOME) is None
    said = 'Write-Output "a `"; Remove-Item -Recurse C:/ `" b"'
    assert check_command(said, shell="pwsh", cwd=CWD, workspace=CWD, home=HOME) is None
