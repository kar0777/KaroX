"""Baseline check: which tests a command reports as failing also fail on the original code.

A test run that lists failing tests leaves the model one question before it can act: did my
change break these, or were they failing already? Without an answer the model stashes its change
and re-runs the whole suite (69% of the bench trials that saw failing tests, 36 s per trial).
The session snapshots the code when it starts (a git commit object; the work tree is not
touched); the first time a test run reports failing test ids, the original code is extracted
into the session directory once, and only those tests run there. The result is appended to the
command's output as plain facts.

pytest only for now (node ids in the short summary, ``FAILED path::name``)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from karox6.tools.proc import ProcessRun
from karox6.tools.shell import ShellInfo, shell_env

PYTEST = re.compile(r"\b(py\.test|pytest)\b")
INTERPRETER = re.compile(r"(\S*python[\w.-]*)\s+-m\s+pytest\b")
OWN_BASELINE = re.compile(r"git stash|git show HEAD:|git checkout\b|git worktree\b")
FAILING = re.compile(r"^(?:FAILED|ERROR) (\S+::\S+?)(?: - |$)", re.M)
OUTCOME = re.compile(r"^(PASSED|FAILED|ERROR|XPASS|XFAIL|SKIPPED) (\S+::\S+?)(?: - |$)", re.M)
NOT_FOUND = re.compile(r"ERROR: not found: (\S+)")
MAX_IDS = 30
RUN_TIMEOUT_S = 90.0
SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".nox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".hypothesis",
    ".cache",
}
MAX_COPY_BYTES = 300 * 1024 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024


def _git(root: Path, *args: str, timeout: float = 30) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


@dataclass(slots=True)
class Baseline:
    root: Path  # repository top level
    rel: Path  # the workspace inside it
    rev: str  # commit object holding the code as the session found it
    session_dir: Path
    shell: ShellInfo
    tree: Path | None = None
    broken: bool = False  # extraction failed once: stay quiet for the rest of the session
    results: dict[str, str] = field(default_factory=dict)  # node id -> pass | fail | absent | skip
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @classmethod
    def snapshot(cls, workspace: Path, session_dir: Path, shell: ShellInfo) -> Baseline | None:
        """Record the code as it is now (tracked files, including uncommitted edits)."""
        top = _git(workspace, "rev-parse", "--show-toplevel")
        if top is None or top.returncode != 0:
            return None
        root = Path(top.stdout.decode("utf-8", "replace").strip())
        stash = _git(root, "stash", "create")  # a commit of the dirty tree; empty when clean
        rev = stash.stdout.decode().strip() if stash is not None and stash.returncode == 0 else ""
        if not rev:
            head = _git(root, "rev-parse", "HEAD")
            if head is None or head.returncode != 0:
                return None
            rev = head.stdout.decode().strip()
        try:
            rel = workspace.resolve().relative_to(root.resolve())
        except ValueError:
            rel = Path()
        return cls(root=root, rel=rel, rev=rev, session_dir=session_dir, shell=shell)

    async def annotate(
        self, command: str, output: str, env: dict[str, str], deadline: float | None = None
    ) -> str:
        """The note for a pytest run's output, or "" when there is nothing to say."""
        if self.broken or not PYTEST.search(command) or OWN_BASELINE.search(command):
            return ""
        ids = list(dict.fromkeys(FAILING.findall(output)))[:MAX_IDS]
        if not ids:
            return ""
        started = time.monotonic()
        async with self._lock:
            todo = [i for i in ids if i not in self.results]
            if todo:
                budget = RUN_TIMEOUT_S
                if deadline is not None:
                    budget = min(budget, deadline - time.monotonic() - 30)
                if budget < 10:
                    return ""
                match = INTERPRETER.search(command)
                python = match.group(1) if match else "python"
                if not await self._run(todo, python, env, budget):
                    return ""
        return self._note(ids, time.monotonic() - started)

    async def _run(self, ids: list[str], python: str, env: dict[str, str], budget: float) -> bool:
        tree = await asyncio.to_thread(self._extract)
        if tree is None:
            return False
        cwd = tree / self.rel
        left = [i for i in ids if (cwd / i.split("::", 1)[0]).exists()]
        for i in ids:
            if i not in left:
                self.results[i] = "absent"
        deadline = time.monotonic() + budget
        for _attempt in range(2):  # a test the change added aborts the run: drop it, run again
            if not left:
                return True
            text, code = await self._pytest(cwd, python, left, env, deadline - time.monotonic())
            if text is None:
                return False
            # pytest names a missing id by its absolute path: match on the id's tail
            reported = [m.replace("\\", "/") for m in NOT_FOUND.findall(text)]
            missing = {i for i in left if any(m.endswith(i) for m in reported)}
            if code == 4 and missing:
                for i in missing:
                    self.results[i] = "absent"
                left = [i for i in left if i not in missing]
                continue
            seen = {}
            for kind, node in OUTCOME.findall(text):
                seen[node] = {
                    "PASSED": "pass",
                    "XPASS": "pass",
                    "FAILED": "fail",
                    "ERROR": "fail",
                    "XFAIL": "fail",
                    "SKIPPED": "skip",
                }[kind]
            if not seen:
                return False  # collection broke or the output is not pytest's: say nothing
            for i in left:
                self.results[i] = seen.get(i, "absent")
            return True
        return bool(not left)

    async def _pytest(
        self, cwd: Path, python: str, ids: list[str], env: dict[str, str], budget: float
    ) -> tuple[str | None, int | None]:
        if budget < 5:
            return None, None
        quoted = " ".join("'" + i.replace("'", "'\\''") + "'" for i in ids)
        command = f"{python} -m pytest -q -rA -p no:cacheprovider {quoted}"
        paths = [str(cwd), str(cwd / "src")]
        extra = dict(env)
        old = extra.get("PYTHONPATH") or os.environ.get("PYTHONPATH")
        extra["PYTHONPATH"] = os.pathsep.join(paths + ([old] if old else []))
        log = self.session_dir / "baseline" / f"run-{int(time.time() * 1000)}.log"
        try:
            run = await ProcessRun.start(
                self.shell.argv(command, script=log.with_suffix(".sh")),
                cwd=cwd,
                env=shell_env(extra),
                log_path=log,
                command=command,
            )
        except OSError:
            return None, None
        try:
            finished = await run.wait(budget)
        except BaseException:
            await run.kill_on_cancel()
            raise
        if not finished:
            await run.kill()
            return None, None
        text, _ = run.output_text()
        return text, run.returncode

    def _extract(self) -> Path | None:
        """The original code under the session directory: tracked files from the snapshot,
        plus ignored build products from the work tree (compiled extensions, generated
        version files) that a test run needs."""
        if self.tree is not None or self.broken:
            return self.tree
        tree = self.session_dir / "baseline" / "tree"
        try:
            if tree.exists():
                shutil.rmtree(tree)
            tree.mkdir(parents=True)
            archive = tree.parent / "tree.tar"
            with archive.open("wb") as fh:
                done = subprocess.run(
                    ["git", "archive", "--format=tar", self.rev],
                    cwd=self.root,
                    stdout=fh,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    timeout=120,
                    check=False,
                )
            if done.returncode != 0:
                raise OSError("git archive failed")
            with tarfile.open(archive) as tar:
                tar.extractall(tree, filter="data")
            archive.unlink()
            self._copy_ignored(tree)
        except (OSError, subprocess.TimeoutExpired, tarfile.TarError):
            self.broken = True
            with contextlib.suppress(OSError):
                shutil.rmtree(tree)
            return None
        self.tree = tree
        return tree

    def _copy_ignored(self, tree: Path) -> None:
        listed = _git(self.root, "ls-files", "-z", "-o", "-i", "--exclude-standard", timeout=60)
        if listed is None or listed.returncode != 0:
            return
        total = 0
        for raw in listed.stdout.split(b"\0"):
            if not raw:
                continue
            rel = raw.decode("utf-8", "replace")
            if SKIP_DIRS.intersection(rel.split("/")):
                continue
            src = self.root / rel
            try:
                size = src.stat().st_size
            except OSError:
                continue
            if not src.is_file() or size > MAX_FILE_BYTES or total + size > MAX_COPY_BYTES:
                continue
            dest = tree / rel
            with contextlib.suppress(OSError):
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dest)
                total += size

    def _note(self, ids: list[str], seconds: float) -> str:
        groups: dict[str, list[str]] = {"fail": [], "pass": [], "absent": [], "skip": []}
        for i in ids:
            groups.setdefault(self.results.get(i, ""), []).append(i)
        if not any(groups[k] for k in ("fail", "pass", "absent")):
            return ""

        def names(items: list[str]) -> str:
            shown = ", ".join(items[:10])
            return shown + (f" (+{len(items) - 10} more)" if len(items) > 10 else "")

        lines = [
            f"[baseline check by KaroX ({seconds:.1f} s): these failing tests were also run on the "
            "code as it was when this session started."
        ]
        if groups["fail"]:
            lines.append(
                "Fail there too, so they were failing before your changes: " + names(groups["fail"])
            )
        if groups["pass"]:
            lines.append(f"Pass there, so they fail since your changes: {names(groups['pass'])}")
        if groups["absent"]:
            lines.append(f"Not in the original code (new tests): {names(groups['absent'])}")
        if groups["skip"]:
            lines.append(f"Skipped there: {names(groups['skip'])}")
        return "\n".join(lines) + "]"
