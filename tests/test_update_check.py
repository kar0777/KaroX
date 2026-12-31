"""Which version is newer, and when KaroX asks."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from tests.update_kit import (
    git,
    offline,  # noqa: F401
)

from karox6 import update, update_version

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def test_same_version_new_commits_on_the_same_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = update_version.Installed("6.0.0.dev40", "c" * 40, "karox6/main")
    monkeypatch.setattr(update_version, "installed", lambda *a, **k: mine)
    source = update.Source("https://example.test/r.git", "karox6/main")
    same = lambda _s: ("6.0.0.dev40", "d" * 40)  # noqa: E731
    found = update.check_cached(tmp_path, source, now=5.0, fetch=same)
    assert found == "6.0.0.dev40 (ddddddd)"


def test_a_newer_build_asks_again_instead_of_offering_the_old_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The day-old answer named the head the old build saw; after updating past it the
    chat offered to "update" to that older commit."""
    source = update.Source("https://example.test/r.git", "karox6/main")
    old = update_version.Installed("6.0.0.dev68", "c" * 40, "karox6/main")
    monkeypatch.setattr(update_version, "installed", lambda *a, **k: old)
    first = lambda _s: ("6.0.0.dev68", "d" * 40)  # noqa: E731
    assert update.check_cached(tmp_path, source, now=5.0, fetch=first) == "6.0.0.dev68 (ddddddd)"
    new = update_version.Installed("6.0.0.dev68", "e" * 40, "karox6/main")  # updated past d...
    monkeypatch.setattr(update_version, "installed", lambda *a, **k: new)
    asked: list[str] = []

    def head(_s: update.Source) -> tuple[str, str]:
        asked.append("x")
        return "6.0.0.dev68", "e" * 40

    assert update.check_cached(tmp_path, source, now=6.0, fetch=head) is None
    assert asked == ["x"]  # asked again although the saved answer was minutes old


def test_update_command_reports_errors_as_sentences(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from karox6.cli import main

    missing = tmp_path / "no-such-repo"
    code = main(["update", "--check", "--repo", str(missing), "--branch", "karox6/main"])
    assert code == 1
    err = capsys.readouterr().err
    assert err.startswith("karox: update failed: cannot fetch karox6/main from")
    assert "Traceback" not in err


def test_remote_head_reads_the_version_of_a_non_github_repo(tmp_path: Path) -> None:
    """Only github.com has a raw-URL; any other host used to get version="" and the
    daily check reported nothing forever. A blobless one-commit clone reads the file."""
    repo = tmp_path / "origin"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "karox6/main")
    pkg = repo / "src" / "karox6"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "9.9.dev1"\n', encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    head = git(repo, "rev-parse", "HEAD").strip()
    version, commit = update.remote_head(update.Source(str(repo), "karox6/main"), timeout=60)
    assert (version, commit) == ("9.9.dev1", head)


def test_check_cached_survives_a_corrupt_checked_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "checked": "x" raised ValueError outside the suppress: the check thread died
    before fetch/write and never ran again. Now it refetches and heals the file."""
    monkeypatch.setattr(
        update_version, "installed", lambda *a, **k: update_version.Installed("6.0.0.dev40")
    )
    source = update.Source("https://example.test/r.git", "karox6/main")
    path = tmp_path / update.STATE_FILE
    path.write_text(
        json.dumps({"repo": source.repo, "branch": source.branch, "checked": "x"}), encoding="utf-8"
    )
    asked = []
    fetch = lambda s: (asked.append(s.branch), ("6.0.0.dev41", "a" * 40))[1]  # noqa: E731
    assert update.check_cached(tmp_path, source, now=5000.0, fetch=fetch) == "6.0.0.dev41"
    assert asked == ["karox6/main"]
    assert json.loads(path.read_text(encoding="utf-8"))["checked"] == 5000.0
