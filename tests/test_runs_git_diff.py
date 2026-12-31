import shutil
import subprocess

import pytest

from karox6.mcp.run_record import git_diff


@pytest.mark.skipif(not shutil.which("git"), reason="git unavailable")
def test_untracked_names_are_not_quoted(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "core.quotePath", "true"], check=True)
    (tmp_path / "Ж файл.txt").write_text("x", encoding="utf-8")
    _, untracked = git_diff(tmp_path)
    assert untracked == ["Ж файл.txt"]


@pytest.mark.skipif(not shutil.which("git"), reason="git unavailable")
def test_git_diff_with_start_head_includes_committed_changes(tmp_path):
    from karox6.tools.files import FileTracker

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "a.txt").write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)

    tracker = FileTracker(repo)
    (repo / "a.txt").write_text("after\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "update"], cwd=repo, check=True)

    text, untracked = git_diff(repo, tracker.git_base)
    assert text is not None
    assert "-before" in text
    assert "+after" in text
    assert untracked == []

    # Unborn repo -> first commit is visible when diffing against None (empty tree)
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=unborn, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=unborn, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=unborn, check=True)
    unborn_tracker = FileTracker(unborn)
    (unborn / "first.txt").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "first.txt"], cwd=unborn, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=unborn, check=True)
    text2, untracked2 = git_diff(unborn, unborn_tracker.git_base)
    assert text2 is not None
    assert "+hello" in text2
    assert untracked2 == []


@pytest.mark.parametrize("slow", ["diff", "ls-files", "hash-object"])
def test_a_git_command_that_takes_too_long_gives_no_diff(tmp_path, monkeypatch, slow):
    def run(argv, **_kwargs):
        if slow in argv:
            raise subprocess.TimeoutExpired(argv, 30)
        return subprocess.CompletedProcess(argv, 0, "true\n", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert git_diff(tmp_path, None) == (None, [])
