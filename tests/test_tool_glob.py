"""Finding files by name."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess

import pytest
from tests.tool_search_kit import (
    backend,  # noqa: F401
    call,
)

from karox6.tools.globs import GlobTool, glob_regex
from karox6.tools.ripgrep import ripgrep
from karox6.tools.search import GrepTool


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        ("*.py", "a/b.py", True),
        ("*.py", "a/b.txt", False),
        ("src/*.py", "src/a.py", True),
        ("src/*.py", "src/sub/a.py", False),
        ("**/test_*.py", "test_a.py", True),
        ("**/test_*.py", "x/test_a.py", True),
        ("*.{a,b}", "x.b", True),
        ("*.{a,b}", "x.c", False),
        ("file?.py", "file1.py", True),
        ("file?.py", "file12.py", False),
        ("[ab].py", "a.py", True),
        ("[!ab].py", "c.py", True),
    ],
)
def test_glob_regex(pattern, path, matches):
    assert bool(glob_regex(pattern).match(path)) is matches


def test_glob_order_and_path(ctx, backend):
    sub = ctx.workspace / "sub"
    sub.mkdir()
    for i in range(3):
        path = sub / f"{i}.py"
        path.touch()
        os.utime(path, (1000 + i, 1000 + i))
    result = call(GlobTool(), ctx, pattern="*.py", path="sub")
    assert result.content.splitlines() == ["sub/2.py", "sub/1.py", "sub/0.py"]


def test_glob_empty(ctx, backend):
    assert call(GlobTool(), ctx, pattern="*.xyz").content == "No files found."


def test_glob_cap(ctx, backend):
    for i in range(105):
        (ctx.workspace / f"{i:03}.txt").touch()
    result = call(GlobTool(), ctx, pattern="*.txt")
    assert "105 files matched" in result.content
    assert "showing the 100 newest" in result.content
    spill = list(ctx.spill_dir.glob("*-glob.txt"))
    assert len(spill) == 1
    assert len(spill[0].read_text().splitlines()) == 105


def test_glob_skips_directories(ctx, backend, monkeypatch):
    monkeypatch.setattr("karox6.tools.globs._git_ls_files", lambda root: None)
    for name in (".git", "node_modules", ".venv"):
        directory = ctx.workspace / name
        directory.mkdir()
        (directory / "hidden.py").touch()
    assert call(GlobTool(), ctx, pattern="*.py").content == "No files found."


def test_glob_gitignore(ctx, backend):
    if not shutil.which("git"):
        pytest.skip("git unavailable")
    subprocess.run(["git", "init", "-q"], cwd=ctx.workspace, check=True, capture_output=True)
    (ctx.workspace / ".gitignore").write_text("ignored*.txt\n")
    (ctx.workspace / "ignored.txt").touch()
    (ctx.workspace / "visible.txt").touch()
    result = call(GlobTool(), ctx, pattern="*.txt")
    assert "visible.txt" in result.content
    assert "ignored.txt" not in result.content
    assert "ignored.txt" in call(GlobTool(), ctx, pattern="ignored*.txt").content


def test_a_huge_untracked_folder_does_not_slow_git_down(ctx, tmp_path, monkeypatch):
    from karox6.tools import files as files_mod
    from karox6.tools.globs import _glob

    repo = tmp_path / "repo"
    (repo / "logs" / "day").mkdir(parents=True)
    (repo / "new").mkdir()
    for n in range(12):
        (repo / "logs" / "day" / f"{n}.log").write_text("x")
    (repo / "new" / "a.py").write_text("x")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    monkeypatch.setattr(files_mod, "FOLDER_FILES", 10)
    monkeypatch.setattr(files_mod, "_heavy", {})
    asked = []
    once = files_mod._git_once

    def slow(workspace, args, limit):
        asked.append(args)
        if len(asked) == 1:
            raise subprocess.TimeoutExpired("git", limit)
        return once(workspace, args, limit)

    monkeypatch.setattr(files_mod, "_git_once", slow)
    tracker = files_mod.FileTracker(repo)
    assert files_mod.heavy_folders(repo) == ("logs",)
    (repo / "new" / "b.py").write_text("x")
    (repo / "logs" / "day" / "more.log").write_text("x")
    (repo / "logs" / "mine.txt").write_text("x")
    tracker.record_write(repo / "logs" / "mine.txt")
    assert tracker.changed_files() == ["logs/mine.txt", "new/b.py"]
    assert _glob(repo, "*.py")
    assert not [p for p in _glob(repo, "*") if p.startswith("logs/")]
    assert len(_glob(repo, "*.log")) == 13  # nothing else matches: looked for everywhere
    assert "day/1.log" in _glob(repo / "logs", "**/*")  # asked for this folder
    assert sorted(_glob(repo / "new", "*")) == ["a.py", "b.py"]
    ctx.workspace = repo
    for searcher in (ripgrep(), None):
        monkeypatch.setattr("karox6.tools.search.ripgrep", lambda exe=searcher: exe)
        found = call(GrepTool(), ctx, pattern="x").content
        assert "a.py" in found
        assert "1.log" not in found
        assert "Not searched: untracked folders with very many files: logs/." in found
        assert "1.log" in call(GrepTool(), ctx, pattern="x", path="logs").content


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        ("{*.ts,*.tsx}", "src/a.tsx", True),
        ("**/{package.json,*.toml}", "a/b/pyproject.toml", True),
        ("{src/**/*.ts,docs/*}", "src/a/b.ts", True),
        ("{src/**/*.ts,docs/*}", "lib/b.ts", False),
        ("*.{a,{b,c}}", "x.c", True),
        ("{a", "{a", True),
        (r"src\*.py", "src/a.py", True),
        (r"\[id\].ts", "app/[id].ts", True),
    ],
)
def test_glob_regex_braces_and_escapes(pattern, path, matches):
    assert bool(glob_regex(pattern).match(path)) is matches


def test_glob_takes_absolute_patterns_and_folders_in_brackets(ctx):
    page = ctx.workspace / "app" / "[id]" / "page.tsx"
    page.parent.mkdir(parents=True)
    page.write_text("x")
    for pattern in (f"{ctx.workspace.as_posix()}/app/**/*.tsx", "app/[id]/page.tsx", "./app/**"):
        result = asyncio.run(GlobTool().run({"pattern": pattern}, ctx))
        assert result.content == "app/[id]/page.tsx", pattern
