"""`karox update`: install the newest KaroX from its git branch into this environment.

The source is a branch of a git repository (``karox6/main`` of the project's GitHub
repository by default; ``update_repo`` / ``update_branch`` in config.toml or
``KAROX_UPDATE_REPO`` / ``KAROX_UPDATE_BRANCH`` change it). Each update:

1. clones that branch into a new temporary folder (never into a working copy),
2. compares its version and commit with the installed ones and lists the commits between,
3. writes ``karox6/_build.py`` (repository, branch, commit) into the clone and builds the
   wheel with this interpreter's pip (or uv, for an environment made without pip),
4. checks the wheel before touching the installation: its version, and that it starts
   (``--version``) from a scratch folder,
5. installs its dependencies, then the wheel itself (``pip install --force-reinstall
   --no-deps``) into the interpreter KaroX runs on (``sys.executable``).

A failure at any step leaves the installed KaroX as it was. On Windows a running
launcher cannot be overwritten but can be renamed: the launchers are moved aside to
``*.exe.old`` before pip runs (and put back if it fails) and deleted on a later start.

The background check of the chat (:func:`check_cached`) asks the network at most once a
day, reads only the branch's version file and commit, and never installs anything.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from karox6 import update_version
from karox6.tui_text import _plain_text
from karox6.update_install import _build_wheel, _check_wheel, _cleanup_old_launchers, _install
from karox6.update_process import UpdateError, _git, _git_ok, _no_secrets, _remove_tree, _run, arm
from karox6.update_version import _VERSION_LINE, Installed, newer

DEFAULT_REPO = "https://github.com/kar0777/KaroX.git"
DEFAULT_BRANCH = "karox6/main"
CHECK_EVERY_S = 24 * 3600
STATE_FILE = "update-check.json"


Out = Callable[[str], None]


@dataclass(frozen=True, slots=True)
class Source:
    repo: str = DEFAULT_REPO
    branch: str = DEFAULT_BRANCH

    @property
    def shown(self) -> str:
        """The repository without a name and password in its address: what is printed and
        kept in files."""
        return _no_secrets(self.repo)

    @classmethod
    def from_settings(
        cls,
        settings: dict[str, Any] | None = None,
        repo: str | None = None,
        branch: str | None = None,
    ) -> Source:
        settings = settings or {}
        return cls(
            repo=repo
            or os.environ.get("KAROX_UPDATE_REPO")
            or settings.get("update_repo")
            or DEFAULT_REPO,
            branch=branch
            or os.environ.get("KAROX_UPDATE_BRANCH")
            or settings.get("update_branch")
            or DEFAULT_BRANCH,
        )


@dataclass(slots=True)
class Result:
    status: str  # "updated" | "current" | "older" | "available"
    old: Installed
    new_version: str
    new_commit: str
    changes: list[str] = field(default_factory=list)


# -- the update itself ---------------------------------------------------------------------


def run_update(
    source: Source,
    out: Out,
    *,
    python: str | None = None,
    force: bool = False,
    check_only: bool = False,
    workdir: Path | None = None,
    armed: bool = False,
) -> Result:
    """Clone, compare, build, check and install; raises :class:`UpdateError` on failure.
    ``armed``: the caller ran :func:`arm` when it scheduled this run, so an abort()
    that came before the worker thread started still counts."""
    if not armed:
        arm()
    python = python or sys.executable
    if shutil.which("git") is None:
        raise UpdateError(
            "git is not installed or not on PATH; install Git (https://git-scm.com) and run "
            "`karox update` again"
        )
    old = update_version.installed(python)
    temp = Path(tempfile.mkdtemp(prefix="karox6-update-", dir=workdir))
    try:
        out(f"fetching {source.branch} from {source.shown} ...")
        repo = temp / "repo"
        _git(
            temp,
            "clone",
            "--quiet",
            "--filter=blob:none",
            "--single-branch",
            "--branch",
            source.branch,
            source.repo,
            str(repo),
            what=f"cannot fetch {source.branch} from {source.shown}",
            timeout=600,
        )
        head = _git(repo, "rev-parse", "HEAD").strip()
        version = _read_version(repo / "src" / "karox6" / "__init__.py")
        status = _compare(repo, old, version, head)
        changes = _changes(repo, old, head) if status != "older" else []
        result = Result(status, old, version, head, changes)
        if check_only or (status in ("current", "older") and not force):
            return result
        _cleanup_old_launchers(python)
        (repo / "src" / "karox6" / "_build.py").write_text(
            '"""Written by `karox update`: where this build came from."""\n\n'
            f"REPO = {source.shown!r}\nBRANCH = {source.branch!r}\nCOMMIT = {head!r}\n",
            encoding="utf-8",
            newline="\n",
        )
        out(f"building KaroX {version} ({head[:7]}) ...")
        wheel = _build_wheel(python, repo, temp / "dist")
        out("checking the new build ...")
        requires = _check_wheel(python, wheel, version, temp / "check")
        out("installing ...")
        _install(python, wheel, requires)
        now = update_version.installed(python, ask=True)
        if now.version != version:
            raise UpdateError(
                f"pip reported success but KaroX {now.version} is installed, not {version}; "
                f"run `{python} -m pip install --force-reinstall {wheel.name}` to see why"
            )
        result.status = "updated"
        return result
    finally:
        _remove_tree(temp)


def _compare(repo: Path, old: Installed, version: str, head: str) -> str:
    if old.commit and old.commit == head:
        return "current"
    if newer(version, old.version):
        return "available"
    if newer(old.version, version):
        return "older"
    if not old.commit:
        return "current"  # same version, build unknown (installed some other way)
    known = _git_ok(repo, "merge-base", "--is-ancestor", head, old.commit)
    return "current" if known else "available"


def _changes(repo: Path, old: Installed, head: str, limit: int = 30) -> list[str]:
    """Titles of the commits between the installed build and ``head``, newest first."""
    base = ""
    if old.commit and _git_ok(repo, "cat-file", "-e", f"{old.commit}^{{commit}}"):
        base = old.commit
    elif old.version and old.version != "0":
        found = _git(
            repo,
            "log",
            "--format=%H",
            "-S",
            f'__version__ = "{old.version}"',
            "--",
            "src/karox6/__init__.py",
            check=False,
        ).split()
        base = found[-1] if found else ""  # the oldest: where that version was set
    span = f"{base}..{head}" if base else head
    log = _git(repo, "log", "--no-merges", f"-{limit + 1}", "--format=%h %s", span, check=False)
    lines = [line for line in log.splitlines() if line.strip()]
    if len(lines) > limit:
        lines = [*lines[:limit], "..."]
    return lines


def _read_version(init: Path) -> str:
    try:
        match = _VERSION_LINE.search(init.read_text(encoding="utf-8"))
    except OSError as exc:
        raise UpdateError(f"the branch has no {init.name} of karox6 ({exc})") from exc
    if match is None:
        raise UpdateError("the branch's karox6/__init__.py has no __version__")
    return match.group(1)


# -- background check ----------------------------------------------------------------------


def check_cached(
    home: Path,
    source: Source,
    *,
    now: float | None = None,
    fetch: Callable[[Source], tuple[str, str]] | None = None,
) -> str | None:
    """The newer version on the branch ("6.0.0.dev41", or "6.0.0.dev40 (abc1234)" for new
    commits of the same version), or None. Asks the network at most once a day (the
    answer is kept in ``home/update-check.json``); errors count as "nothing new"."""
    now = time.time() if now is None else now
    path = home / STATE_FILE
    state: dict[str, Any] = {}
    with contextlib.suppress(OSError, ValueError):
        state = json.loads(path.read_text(encoding="utf-8"))
    # An unreadable timestamp counts as "never fresh": the check refetches and the
    # corrupt state heals on write. float() inside the suppress — a string value used
    # to kill the daemon thread before fetch/write, disabling the check for good.
    checked = float("inf")
    if isinstance(state, dict):
        with contextlib.suppress(TypeError, ValueError):
            checked = float(state.get("checked", 0))
    mine = update_version.installed()
    # The answer is about the build that asked: after an update (any way) the day-old
    # answer compared the branch's old head with the new build ("update to d582163"
    # right after installing something newer), so a different build asks again.
    fresh = (
        isinstance(state, dict)
        and state.get("repo") == source.shown
        and state.get("branch") == source.branch
        and state.get("installed", "") == mine.commit
        and 0 <= now - checked < CHECK_EVERY_S
    )
    if not fresh:
        try:
            version, commit = (fetch or remote_head)(source)
        except Exception:
            version, commit = "", ""
        state = {
            "repo": source.shown,
            "branch": source.branch,
            "checked": now,
            "version": version,
            "commit": commit,
            "installed": mine.commit,
        }
        with contextlib.suppress(OSError):
            home.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(state), encoding="utf-8")
        _cleanup_old_launchers()
    version = str(state.get("version") or "")
    commit = str(state.get("commit") or "")
    if version and newer(version, mine.version):
        return version
    if (
        version == mine.version
        and commit
        and mine.commit
        and commit != mine.commit
        and mine.branch == source.branch
    ):
        return f"{version} ({commit[:7]})"
    return None


def remote_head(source: Source, timeout: float = 8.0) -> tuple[str, str]:
    """(version, commit) at the tip of the branch, without a full clone: ``git ls-remote``
    for the commit, the raw version file on GitHub, and a blobless one-commit clone for
    every other host (they have no raw-file URL, so the version used to come back as ""
    and the daily check silently reported nothing forever)."""
    commit = ""
    if shutil.which("git"):
        proc = _run(
            ["git", "ls-remote", source.repo, f"refs/heads/{source.branch}"], timeout=timeout
        )
        if proc.returncode == 0 and proc.stdout.strip():
            commit = proc.stdout.split()[0]
    version = ""
    match = re.match(r"https://github\.com/([^/]+)/([^/]+?)(?:\.git)?/?$", source.repo)
    if match:
        import httpx

        ref = commit or source.branch
        url = (
            f"https://raw.githubusercontent.com/{match.group(1)}/{match.group(2)}/"
            f"{ref}/src/karox6/__init__.py"
        )
        response = httpx.get(url, timeout=timeout, follow_redirects=True)
        if response.status_code == 200:
            found = _VERSION_LINE.search(response.text)
            version = found.group(1) if found else ""
    if not version and shutil.which("git"):
        tmp = Path(tempfile.mkdtemp(prefix="karox6-head-"))
        try:
            clone = tmp / "r"
            proc = _run(
                [
                    "git",
                    "clone",
                    "--quiet",
                    "--depth",
                    "1",
                    "--filter=blob:none",
                    "--branch",
                    source.branch,
                    source.repo,
                    str(clone),
                ],
                timeout=timeout,
            )
            if proc.returncode == 0:
                head = _git(clone, "rev-parse", "HEAD", check=False).strip()
                if head:
                    commit = head  # ls-remote's sha or the moved tip — the fetched one
                show = _git(clone, "show", "HEAD:src/karox6/__init__.py", check=False)
                found = _VERSION_LINE.search(show)
                version = found.group(1) if found else ""
        finally:
            _remove_tree(tmp)
    return version, commit


def describe(result: Result) -> list[str]:
    """What happened, as lines for the terminal."""
    old = result.old.version + (f" ({result.old.commit[:7]})" if result.old.commit else "")
    new = f"{result.new_version} ({result.new_commit[:7]})"
    if result.status == "current":
        lines = [f"KaroX {old} is up to date."]
    elif result.status == "older":
        lines = [
            f"KaroX {old} is newer than the branch ({new}); nothing to do "
            "(`karox update --force` installs the branch's build anyway)."
        ]
    else:
        head = (
            f"updated: {old} -> {new}"
            if result.status == "updated"
            else f"update available: {old} -> {new}"
        )
        lines = [head]
        if result.changes:
            lines.append("changes:")
            lines += [f"  {line}" for line in result.changes]
    # Versions and commit subjects are bytes the remote repo wrote — strip terminal
    # controls before they reach a tty (`karox update`, the chat's /update).
    return [_plain_text(line) for line in lines]
