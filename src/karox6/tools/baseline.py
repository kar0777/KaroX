"""Baseline check: which tests a command reports as failing also fail on the original code.

A test run that lists failing tests leaves the model one question before it can act: did my
change break these, or were they failing already? Without an answer the model stashes its change
and re-runs the whole suite (69% of the bench trials that saw failing tests, 36 s per trial).
The session snapshots the code when it starts (a git commit object; the work tree is not
touched); the first time a test run reports failing test ids, the original code is extracted
into the session directory once, and only those tests run there, with the interpreter's own
import paths into the project pointed at the snapshot. The result is appended to the
command's output as observations.

pytest only for now (node ids in the short summary, ``FAILED path::name``)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from karox6.tools.base import msys_to_windows
from karox6.tools.proc import ProcessRun
from karox6.tools.shell import ShellInfo, shell_env

PYTEST = re.compile(r"\b(py\.test|pytest)\b")
INTERPRETER = re.compile(
    r"""(?:"([^"]*python[^"]*)"|'([^']*python[^']*)'|(\S*python[\w.-]*))\s+-m\s+"""
    r"(?:pytest|unittest)\b"
)
UNITTEST = re.compile(r"(?:^|\s)-m\s+unittest\b")
# `FAIL: test_x (pkg.mod.Class.test_x)` (3.11+) or `(pkg.mod.Class)` (older)
UT_FAILING = re.compile(r"^(?:FAIL|ERROR): (\w+) \(([\w.]+)\)", re.M)
# -v lines: `test_x (pkg.mod.Class.test_x) ... ok`, a docstring line may come between
UT_OUTCOME = re.compile(
    r"^(\w+) \(([\w.]+)\)(?:\n[^\n]*?)? \.\.\. "
    r"(ok|FAIL|ERROR|skipped|expected failure|unexpected success)",
    re.M,
)
FAILED_LOAD = "unittest.loader._FailedTest"
UT_KIND = {
    "ok": "pass",
    "unexpected success": "unknown",
    "FAIL": "fail",
    "ERROR": "fail",
    "expected failure": "unknown",
    "skipped": "skip",
}
UT_FIXTURES = {"setUpClass", "tearDownClass", "setUpModule", "tearDownModule"}
# `discover -s tests [-t .]`: ids are importable from the top-level directory (default: -s)
UT_START = re.compile(r"\s(?:-s|--start-directory)\s+(\S+)")
UT_TOP = re.compile(r"\s(?:-t|--top-level-directory)\s+(\S+)")
OWN_BASELINE = re.compile(r"git stash|git show HEAD:|git checkout\b|git worktree\b")
CD = re.compile(r"""(?:^|&&|;|\n)\s*cd\s+("[^"]+"|'[^']+'|[^\s;&|]+)\s*(?=&&|;|\n)""")
FAILING = re.compile(r"^(?:FAILED|ERROR) (\S+::\S+?)(?: - |$)", re.M)
OUTCOME = re.compile(r"^(PASSED|FAILED|ERROR|XPASS|XFAIL|SKIPPED) (\S+::\S+?)(?: - |$)", re.M)
NOT_FOUND = re.compile(r"ERROR: not found: (\S+)")
# the user drives pytest's options or reporting itself: a report of ours could change the run
JUNIT_OFF = re.compile(
    r"--junit|\bjunit_(?:family|prefix|suite_name|logging|log_passing_tests|duration_report)\b"
    r"|no:junitxml|\bPYTEST_ADDOPTS=|\bPYTEST_PLUGINS=|(?:^|\s)-c\s|--config-file"
)
CONFIG_FILES = ("pytest.ini", ".pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")
MAX_IDS = 30
RUN_TIMEOUT_S = 90.0
# The user's pytest options that select, stop, report or parallelise a run: the re-run names
# its tests itself and reads its own report. Every other option (`-c ci.ini`, `-o x=y`,
# `-p plugin`, `--reactor=none`) can change an outcome and is passed on.
DROP_OPTIONS = {
    "-k", "-m", "-x", "-q", "-v", "-s", "-l", "-n", "-r", "--exitfirst", "--maxfail",
    "--lf", "--last-failed", "--ff", "--failed-first", "--nf", "--new-first", "--sw",
    "--stepwise", "--stepwise-skip", "--tb", "--verbose", "--quiet", "--deselect", "--ignore",
    "--ignore-glob", "--co", "--collect-only", "--junitxml", "--junit-xml", "--durations",
    "--durations-min", "--numprocesses", "--dist", "--color", "--code-highlight", "--pdb",
    "--trace", "--html", "--json-report", "--json-report-file", "--basetemp", "--cache-clear",
    "--log-file", "--capture", "--no-header", "--no-summary", "--showlocals", "--report-log",
    "--result-log", "--maxprocesses", "--looponfail", "-f",
}  # fmt: skip
TAKES_VALUE = {
    "-k", "-m", "-p", "-c", "-o", "-n", "-W", "-r", "--tb", "--maxfail", "--deselect",
    "--ignore", "--ignore-glob", "--rootdir", "--confcutdir", "--basetemp", "--junitxml",
    "--junit-xml", "--cov-report", "--cov-config", "--durations", "--durations-min", "--dist",
    "--numprocesses", "--color", "--capture", "--import-mode", "--log-level", "--log-file",
    "--log-cli-level", "--timeout", "--ds", "--override-ini", "--config-file", "--html",
    "--json-report-file", "--report-log", "--maxprocesses", "--pythonwarnings",
}  # fmt: skip
STOP_TOKENS = set("|&;<>()")
# `MODE=integration pytest`: a variable the re-run would not have (PYTHONPATH is handled)
ENV_ASSIGN = re.compile(r"(?:^|[\s;&|(])(?!PYTHONPATH=)[A-Za-z_]\w*=")
ALONE_MAX = 5  # tests checked one by one on the current code


def pytest_options(command: str, run_dir: Path | None = None) -> list[str] | None:
    """The options of the command's pytest call that can change a test's outcome (see
    DROP_OPTIONS); positional test paths are dropped. None when they cannot be told (two
    pytest calls, options from PYTEST_ADDOPTS on the command line, `-qc ci.ini`).
    ``run_dir``: where a bare word after an unknown option is checked for being a path."""
    found = PYTEST.search(command)
    if found is None:
        return []
    if len(PYTEST.findall(command)) > 1 or "PYTEST_ADDOPTS" in command:
        return None
    lexer = shlex.shlex(command[found.end() :], posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:  # an unclosed quote
        return None
    kept: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if set(tok) <= STOP_TOKENS:
            break
        if not tok.startswith("-") or tok == "-":
            continue  # a test path or node id
        name = tok.split("=", 1)[0] if tok.startswith("--") else tok
        if not tok.startswith("--") and len(tok) > 2:  # `-xvs`, `-rA`, `-kexpr`, `-n4`
            letter = tok[:2]
            if letter in ("-k", "-m", "-n", "-r"):
                continue  # the value is attached
            flags = tok[1:]
            if any(f"-{c}" in TAKES_VALUE for c in flags[:-1]):
                return None  # `-qcci.ini`: where the flags end is unclear
            if f"-{flags[-1]}" in TAKES_VALUE:  # `-qc ci.ini`: the last flag takes the next word
                return None
            if not all(f"-{c}" in DROP_OPTIONS for c in flags):
                kept.append(tok)
            continue
        value: list[str] = []
        nxt = tokens[i] if i < len(tokens) else ""
        usable = bool(nxt) and not set(nxt) <= STOP_TOKENS
        if name in TAKES_VALUE and "=" not in tok:
            if usable:
                value, i = [nxt], i + 1
        elif (
            usable
            and name.startswith("--")
            and name not in DROP_OPTIONS
            and "=" not in tok
            and not nxt.startswith("-")
            and "::" not in nxt
            and "/" not in nxt.replace(chr(92), "/")
            and not nxt.endswith(".py")
            and not (run_dir is not None and (run_dir / nxt).exists())
        ):
            value, i = [nxt], i + 1  # an unknown option with its value: `--reactor none`
        if name not in DROP_OPTIONS:
            kept += [tok, *value]
    return kept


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
# Where the interpreter imports project code from: sys.path, plus the package directories that
# setuptools' editable finders map (they are not on sys.path).
IMPORT_PATHS = r"""
import ast, glob, os, re, site, sys
out = list(sys.path)
dirs = list(getattr(site, "getsitepackages", lambda: [])()) + [site.getusersitepackages()]
for d in dirs:
    for f in glob.glob(os.path.join(d, "__editable___*finder.py")):
        try:
            m = re.search(r"^MAPPING[^=]*=\s*(\{.*?\})\s*$", open(f).read(), re.M | re.S)
            for name, p in ast.literal_eval(m.group(1)).items():
                for _ in name.split("."):  # `kfp.kubernetes` is imported from two levels up
                    p = os.path.dirname(p)
                out.append(p)
        except Exception:
            pass
print("\n".join(p for p in out if p))
"""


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


def read_junit(path: Path) -> list[tuple[str, str]]:
    """(classname, name) of each failing case in a JUnit report, then the report is removed.
    The classname is the node id's path (dotted, without ``.py``) plus its classes; the
    ``file`` attribute is not used: for an inherited test method it names the base class's
    file."""
    cases: list[tuple[str, str]] = []
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return cases
    finally:
        with contextlib.suppress(OSError):
            path.unlink()
    for case in root.iter("testcase"):
        if case.find("failure") is None and case.find("error") is None:
            continue
        classname, name = case.get("classname") or "", case.get("name") or ""
        if classname and name:
            cases.append((classname, name))
    return cases


def _dotted(name: str, where: str) -> str:
    """unittest's id for a test: 3.11+ prints it whole, older versions print the class."""
    return where if where.endswith("." + name) else f"{where}.{name}"


def _relative(node: str, tree: Path, cwd: Path) -> str:
    """A repository-relative node id as an argument for pytest running in ``cwd``."""
    file, _, rest = node.partition("::")
    rel = Path(os.path.relpath(tree / file, cwd)).as_posix()
    return f"{rel}::{rest}"


def _inside(path: Path, root: Path) -> Path | None:
    try:
        return path.resolve().relative_to(root.resolve())
    except (ValueError, OSError):
        return None


@dataclass(slots=True)
class Baseline:
    root: Path  # repository top level
    workspace: Path
    rev: str  # commit object holding the code as the session found it
    session_dir: Path
    shell: ShellInfo
    tree: Path | None = None
    broken: bool = False  # extraction failed once: stay quiet for the rest of the session
    # (directory the ids are relative to, node id) -> pass | fail | absent | skip | unknown
    results: dict[tuple[str, str], str] = field(default_factory=dict)
    import_dirs: dict[str, list[str]] = field(default_factory=dict)  # python -> project dirs
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _extracting: asyncio.Future[Path | None] | None = None
    _round: int = 0  # raised by ``drop_tree``: an extraction from before it does not count
    _tree_lock: threading.Lock = field(default_factory=threading.Lock)
    configs: dict[str, str] = field(default_factory=dict)  # run dir -> pytest config text
    untracked: frozenset[str] = frozenset()  # untracked files at the start: not in the snapshot

    @classmethod
    def snapshot(cls, workspace: Path, session_dir: Path, shell: ShellInfo) -> Baseline | None:
        """Record the code as it is now (tracked files, including uncommitted edits)."""
        top = _git(workspace, "rev-parse", "--show-toplevel")
        if top is None or top.returncode != 0:
            return None
        root = Path(top.stdout.decode("utf-8", "replace").strip())
        stash = _git(root, "stash", "create")  # a commit of the dirty tree; empty when clean
        if stash is not None and stash.returncode != 0:
            # it refuses while only the files' times differ from the index (a fresh copy, a
            # container image); `git status` brings the index up to date
            _git(root, "status", "--porcelain", "-uno")
            stash = _git(root, "stash", "create")
        if stash is None or stash.returncode != 0:
            return None  # HEAD would silently drop edits present at the start: no check
        rev = stash.stdout.decode().strip()
        if not rev:
            head = _git(root, "rev-parse", "HEAD")
            if head is None or head.returncode != 0:
                return None
            rev = head.stdout.decode().strip()
        listed = _git(root, "ls-files", "-z", "-o", "--exclude-standard", timeout=60)
        if listed is None or listed.returncode != 0:
            return None  # which files the snapshot lacks is unknown: no claim of absence
        untracked = frozenset(
            raw.decode("utf-8", "replace") for raw in listed.stdout.split(b"\0") if raw
        )
        return cls(
            root=root,
            workspace=workspace,
            rev=rev,
            session_dir=session_dir,
            shell=shell,
            untracked=untracked,
        )

    async def annotate(
        self,
        command: str,
        output: str,
        env: dict[str, str],
        deadline: float | None = None,
        cwd: Path | None = None,
        *,
        junit: Path | None = None,
    ) -> str:
        """The note for a pytest run's output, or "" when there is nothing to say.
        ``junit``: the report pytest wrote for this command (``junit_env``); it names the
        failing tests even when the command filtered its output (``| tail``, ``grep``)."""
        found, unit = PYTEST.search(command), UNITTEST.search(command)
        reported = read_junit(junit) if junit is not None else []
        if found and unit:  # which output is whose is unclear
            return ""
        if self.broken or (found or unit) is None or OWN_BASELINE.search(command):
            return ""
        start = (found or unit).start()  # type: ignore[union-attr]
        if ENV_ASSIGN.search(command[:start]):
            return ""  # the re-run would lack the variable the command set
        run_dir = self._run_dir(command[:start], cwd or self.workspace)
        if run_dir is None:
            return ""
        resolved: list[str | None]
        if unit is not None:  # dotted ids, importable from the directory it ran in
            resolved = [
                _dotted(n, d)
                for n, d in UT_FAILING.findall(output)
                if not d.startswith(FAILED_LOAD) and n not in UT_FIXTURES
            ]
        else:
            # one spelling per test (the summary's ids are relative to pytest's rootdir,
            # which may be above the directory it ran in): the path from the repository top
            resolved = [self._resolve(i, run_dir) for i in FAILING.findall(output)]
            resolved += [self._resolve_case(c, n, run_dir) for c, n in reported]
        ids = list(dict.fromkeys(i for i in resolved if i))[:MAX_IDS]
        if not ids:
            return ""
        started = time.monotonic()
        found_ = await self._statuses(
            command, run_dir, unit=unit, ids=ids, env=env, deadline=deadline
        )
        if found_ is None:
            return ""
        return self._note([found_.get(i, "") for i in ids], ids, time.monotonic() - started)

    async def alone_now(
        self,
        command: str,
        ids: list[str],
        env: dict[str, str],
        deadline: float | None = None,
        cwd: Path | None = None,
    ) -> dict[str, str] | None:
        """pass | fail | skip | unknown for repo-relative pytest ids, each run in a pytest
        process of its own on the current code with the command's options. A test that
        passed before the change and passes on its own now too fails only together with the
        rest of its run (order, shared state): "passed before" alone would send the model
        after a regression it cannot see. None where a re-run could differ from the
        command's (a variable set for it) or overwrite its files (a JUnit report)."""
        found = PYTEST.search(command)
        if self.broken or found is None or OWN_BASELINE.search(command) or not ids:
            return None
        if ENV_ASSIGN.search(command[: found.start()]):
            return None
        run_dir = self._run_dir(command[: found.start()], cwd or self.workspace)
        options = pytest_options(command, self.root / run_dir) if run_dir is not None else None
        if run_dir is None or options is None or len(ids) > ALONE_MAX:
            return None
        if "junit" in self._config_text(run_dir) + env.get("PYTEST_ADDOPTS", ""):
            return None
        here = self.root / run_dir
        if not here.is_dir():
            return None
        match = INTERPRETER.search(command)
        python = next((g for g in match.groups() if g), "python") if match else "python"
        found_: dict[str, str] = {}
        async with self._lock:  # the budget starts once the lock is held
            end = time.monotonic() + RUN_TIMEOUT_S
            if deadline is not None:
                end = min(end, deadline - 30)
            for i in ids:
                if end - time.monotonic() < 10:
                    break
                args = [*options, _relative(i, self.root, here)]
                quoted = " ".join(shlex.quote(a) for a in args)
                line = f"{shlex.quote(python)} -m pytest -q -rA -p no:cacheprovider {quoted}"
                text, _ = await self._shell(line, here, env, {}, end)
                kinds = {k for k, _node in OUTCOME.findall(text or "")}
                if kinds & {"FAILED", "ERROR"}:
                    found_[i] = "fail"
                elif "PASSED" in kinds:
                    found_[i] = "pass"
                elif "SKIPPED" in kinds:
                    found_[i] = "skip"
        if not found_:
            return None
        return {i: found_.get(i, "unknown") for i in ids}

    async def statuses(
        self,
        command: str,
        ids: list[str],
        env: dict[str, str],
        deadline: float | None = None,
        cwd: Path | None = None,
    ) -> dict[str, str] | None:
        """pass | fail | absent | skip | unknown on the original code for pytest node ids
        given from the repository top level (the test watch knows them exactly)."""
        found = PYTEST.search(command)
        if self.broken or found is None or OWN_BASELINE.search(command) or not ids:
            return None
        if ENV_ASSIGN.search(command[: found.start()]):
            return None  # the re-run would lack the variable the command set
        run_dir = self._run_dir(command[: found.start()], cwd or self.workspace)
        if run_dir is None:
            return None
        return await self._statuses(
            command, run_dir, unit=None, ids=ids[:MAX_IDS], env=env, deadline=deadline
        )

    async def _statuses(
        self,
        command: str,
        run_dir: Path,
        *,
        unit: re.Match[str] | None,
        ids: list[str],
        env: dict[str, str],
        deadline: float | None,
    ) -> dict[str, str] | None:
        key = run_dir.as_posix()
        top = run_dir
        if unit is not None:
            after = command[unit.end() :]
            where = UT_TOP.search(after) or UT_START.search(after)
            if where:
                top = run_dir / where.group(1).strip("'\"")
            key += "|" + top.as_posix()
        options: list[str] = []
        if unit is None:  # the run's own options: a test may pass only with `-c ci.ini`
            found_options = pytest_options(command, self.root / run_dir)
            if found_options is None:
                return None
            options = found_options
            key += "|" + shlex.join(options)
        started = time.monotonic()
        async with self._lock:
            todo = [i for i in ids if (key, i) not in self.results]
            if todo:
                budget = RUN_TIMEOUT_S
                if deadline is not None:
                    budget = min(budget, deadline - time.monotonic() - 30)
                if budget < 10:
                    return None
                match = INTERPRETER.search(command)
                python = next((g for g in match.groups() if g), "python") if match else "python"
                if unit is not None:
                    done = await self._run_unittest(
                        run_dir, top, key, todo, python=python, env=env, deadline=started + budget
                    )
                else:
                    done = await self._run(
                        run_dir, todo, python, env, started + budget, key=key, options=options
                    )
                if not done:
                    return None
        return {i: self.results.get((key, i), "unknown") for i in ids}

    def junit_env(
        self, command: str, env: dict[str, str], cwd: Path | None = None
    ) -> tuple[dict[str, str], Path] | None:
        """Environment that makes a pytest command write a JUnit report for the check, so
        the failing tests are known when the command filters its output (``| tail``).
        Only where the report cannot change the run: never when the user's command or
        project configures JUnit or pytest options itself, or runs pytest twice."""
        if self.broken or len(PYTEST.findall(command)) != 1 or OWN_BASELINE.search(command):
            return None
        old = env.get("PYTEST_ADDOPTS", os.environ.get("PYTEST_ADDOPTS", ""))
        found = PYTEST.search(command)
        run_dir = self._run_dir(command[: found.start()], cwd or self.workspace) if found else None
        if run_dir is None or JUNIT_OFF.search(command) or "junit" in old:
            return None
        if "junit" in self._config_text(run_dir):
            return None
        path = self.session_dir / "baseline" / f"junit-{time.monotonic_ns()}.xml"
        if any(c in path.as_posix() for c in "%$"):  # pytest expands variables in the path
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        ours = f"--junitxml={shlex.quote(path.as_posix())} -o junit_family=xunit1"
        return {"PYTEST_ADDOPTS": f"{old} {ours}".strip()}, path

    def _config_text(self, run_dir: Path) -> str:
        """The pytest configuration files pytest may read for a run in ``run_dir``."""
        key = run_dir.as_posix()
        if key not in self.configs:
            dirs = dict.fromkeys([self.root / run_dir, *(self.root / run_dir).parents])
            texts = []
            for d in dirs:
                if _inside(d, self.root) is None:
                    break
                texts += [
                    (d / n).read_text("utf-8", "replace") for n in CONFIG_FILES if (d / n).is_file()
                ]
            self.configs[key] = "\n".join(texts)
        return self.configs[key]

    def cleanup(self) -> None:
        """Remove reports no one read (a background run whose output was never fetched)."""
        for path in (self.session_dir / "baseline").glob("junit-*.xml"):
            with contextlib.suppress(OSError):
                path.unlink()

    def drop_tree(self) -> None:
        """Free the disk space of the extracted code; a later use extracts it again."""
        with self._tree_lock:
            self._round += 1  # a thread still writing its copy removes it at its end
            tree, self.tree, self._extracting = self.tree, None, None
        if tree is not None:
            shutil.rmtree(tree, ignore_errors=True)

    def _resolve(self, node: str, run_dir: Path, root: Path | None = None) -> str:
        """A summary id, relative to the directory pytest took as its rootdir (the run
        directory or one above it), as a path from the repository top level (of ``root``:
        the work tree or the snapshot)."""
        file, _, rest = node.partition("::")
        bases = [run_dir, *run_dir.parents]
        top = root or self.root
        base = next((b for b in bases if (top / b / file).is_file()), run_dir)
        return f"{posixpath.normpath((base / file).as_posix())}::{rest}"

    def _resolve_case(self, classname: str, name: str, run_dir: Path) -> str | None:
        """A JUnit case as a node id from the repository top level: the longest dotted
        prefix of its classname that is a test file is the path, the rest are classes."""
        parts = classname.split(".")
        bases = [run_dir, *run_dir.parents]
        for k in range(len(parts), 0, -1):
            file = "/".join(parts[:k]) + ".py"
            for base in bases:
                if (self.root / base / file).is_file():
                    path = posixpath.normpath((base / file).as_posix())
                    return "::".join([path, *parts[k:], name])
        return None

    def _run_dir(self, before: str, cwd: Path) -> Path | None:
        """The directory pytest ran in, relative to the repository (ids are relative to it)."""
        here = cwd
        for found in CD.findall(before):
            raw = found.strip("'\"")
            if os.name == "nt" and self.shell.flavor == "git-bash":
                raw = msys_to_windows(raw)
            target = Path(os.path.expanduser(raw))
            here = target if target.is_absolute() else here / target
        return _inside(here, self.root)

    def extract(self) -> asyncio.Future[Path | None]:
        """Start writing the snapshot, unless it is there or being written."""
        if self._extracting is None:
            work = asyncio.to_thread(self._extract, self._round)
            self._extracting = asyncio.ensure_future(work)
        return self._extracting

    async def _prepare(
        self, python: str, env: dict[str, str], deadline: float
    ) -> tuple[Path, list[str]] | None:
        """The extracted snapshot and the import paths into it."""
        tree = await asyncio.shield(self.extract())  # a cancel never races a second extract
        if tree is None:
            return None
        paths = await self._import_paths(python, env, tree, deadline)
        return None if paths is None else (tree, paths)

    async def _run_unittest(
        self,
        run_dir: Path,
        top: Path,
        key: str,
        ids: list[str],
        *,
        python: str,
        env: dict[str, str],
        deadline: float,
    ) -> bool:
        ready = await self._prepare(python, env, deadline)
        if ready is None:
            return False
        tree, paths = ready
        cwd = tree / run_dir
        if not cwd.is_dir():
            return False
        quoted = " ".join(shlex.quote(i) for i in ids)
        command = f"{shlex.quote(python)} -m unittest -v {quoted}"
        extra = {"PYTHONPATH": self._pythonpath([str(tree / top), *paths], env)}
        text, _ = await self._shell(command, cwd, env, extra, deadline)
        if text is None:
            return False
        seen: dict[str, str] = {}
        loads: list[str] = []
        for name, dotted, kind in UT_OUTCOME.findall(text):
            if dotted.startswith(FAILED_LOAD):
                loads.append(name)
            else:
                seen[_dotted(name, dotted)] = UT_KIND[kind]
        for name, dotted in UT_FAILING.findall(text):  # a failing subTest leaves no -v verdict
            if not dotted.startswith(FAILED_LOAD):
                seen[_dotted(name, dotted)] = "fail"
        for name in loads:
            # absent only when unittest says the name does not exist (not a broken import),
            # and only for the one id the name belongs to
            missing = f"has no attribute '{name}'" in text or f"No module named '{name}" in text
            owners = [i for i in ids if name in i.split(".")]
            if missing and len(owners) == 1 and owners[0] not in seen:
                seen[owners[0]] = "absent"
        if not seen:
            return False  # nothing ran: say nothing
        for i in ids:
            self.results[(key, i)] = seen.get(i, "unknown")
        return True

    async def _run(
        self,
        run_dir: Path,
        ids: list[str],
        python: str,
        env: dict[str, str],
        deadline: float,
        *,
        key: str,
        options: list[str],
    ) -> bool:
        ready = await self._prepare(python, env, deadline)
        if ready is None:
            return False
        tree, paths = ready
        left = []
        for i in ids:
            file = i.split("::", 1)[0]
            if (tree / file).is_file():
                left.append(i)
            else:  # an untracked file of the start is not in the snapshot: no claim
                self.results[(key, i)] = "unknown" if file in self.untracked else "absent"
        # from the directory the command ran in: tests may open files relative to it
        cwd = tree / run_dir if (tree / run_dir).is_dir() else tree
        for _attempt in range(2):  # a test the change added aborts the run: drop it, run again
            if not left:
                return True
            args = [_relative(i, tree, cwd) for i in left]
            if "--junitxml" in self._config_text(run_dir) + env.get("PYTEST_ADDOPTS", ""):
                args.append(
                    f"--junitxml={(self.session_dir / 'baseline' / 'rerun.xml').as_posix()}"
                )
            text, code = await self._pytest(
                cwd, python, [*options, *args], env=env, paths=paths, deadline=deadline
            )
            if text is None:
                return False
            # pytest names a missing id by its absolute path: match on the id's tail
            reported = [m.replace("\\", "/") for m in NOT_FOUND.findall(text)]
            missing = {i for i in left if any(m.endswith(i) for m in reported)}
            if code == 4 and missing:
                for i in missing:
                    self.results[(key, i)] = "absent"
                left = [i for i in left if i not in missing]
                continue
            seen: dict[str, str] = {}
            for kind, node in OUTCOME.findall(text):
                seen[self._resolve(node, run_dir, tree)] = {
                    "PASSED": "pass",
                    "XPASS": "pass",
                    "FAILED": "fail",
                    "ERROR": "fail",
                    "XFAIL": "fail",
                    "SKIPPED": "skip",
                }[kind]
            if not seen:
                return False  # collection broke or the output is not pytest's: say nothing
            for i in left:  # not run (-x in addopts, a skip without an id): no claim
                self.results[(key, i)] = seen.get(i, "unknown")
            return True
        return not left

    async def _import_paths(
        self, python: str, env: dict[str, str], tree: Path, deadline: float
    ) -> list[str] | None:
        """PYTHONPATH for the snapshot: every place the interpreter imports project code from,
        moved into the snapshot, ahead of everything else."""
        if python not in self.import_dirs:
            script = self.session_dir / "baseline" / "import_paths.py"
            script.write_text(IMPORT_PATHS, encoding="utf-8")
            word = msys_to_windows(python) if os.name == "nt" else python
            path = env.get("PATH") or os.environ.get("PATH")
            text, code = await self._start(  # no shell: PowerShell would only print a quoted path
                [shutil.which(word, path=path) or word, str(script)],
                self.workspace,
                env,
                deadline,
            )
            if text is None or code != 0:
                return None
            dirs: list[str] = []
            for raw_line in text.splitlines():
                line = raw_line.strip()
                rel = _inside(Path(line), self.root) if line else None
                if rel is not None and rel.as_posix() not in dirs:
                    dirs.append(rel.as_posix())
            self.import_dirs[python] = dirs
        moved = [str(tree / d) for d in self.import_dirs[python]]
        for extra in (tree, tree / "src"):
            if str(extra) not in moved:
                moved.append(str(extra))
        return moved

    async def _pytest(
        self,
        cwd: Path,
        python: str,
        ids: list[str],
        *,
        env: dict[str, str],
        paths: list[str],
        deadline: float,
    ) -> tuple[str | None, int | None]:
        quoted = " ".join(shlex.quote(i) for i in ids)
        command = f"{shlex.quote(python)} -m pytest -q -rA -p no:cacheprovider {quoted}"
        extra = {"PYTHONPATH": self._pythonpath(paths, env)}
        return await self._shell(command, cwd, env, extra, deadline)

    def _pythonpath(self, front: list[str], env: dict[str, str]) -> str:
        """``front`` (snapshot paths), then the user's entries that lie outside the
        repository (inside it they would import the changed code; ``_import_paths``
        already moved them into the snapshot)."""
        old = env.get("PYTHONPATH") or os.environ.get("PYTHONPATH") or ""
        kept = [e for e in old.split(os.pathsep) if e and _inside(Path(e), self.root) is None]
        return os.pathsep.join(front + kept)

    async def _shell(
        self, command: str, cwd: Path, env: dict[str, str], extra: dict[str, str], deadline: float
    ) -> tuple[str | None, int | None]:
        script = self.session_dir / "baseline" / f"run-{time.monotonic_ns()}.sh"
        argv = self.shell.argv(command, script=script)
        return await self._start(argv, cwd, {**env, **extra}, deadline, command)

    async def _start(
        self, argv: list[str], cwd: Path, env: dict[str, str], deadline: float, command: str = ""
    ) -> tuple[str | None, int | None]:
        budget = deadline - time.monotonic()
        if budget < 3:
            return None, None
        try:
            run = await ProcessRun.start(
                argv,
                cwd=cwd,
                env=shell_env(env),
                log_path=self.session_dir / "baseline" / f"run-{time.monotonic_ns()}.log",
                command=command or shlex.join(argv),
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

    def _extract(self, number: int = 0) -> Path | None:
        """The original code under the session directory: tracked files from the snapshot,
        plus ignored build products from the work tree (compiled extensions, generated
        version files) that a test run needs."""
        if self.tree is not None or self.broken:
            return self.tree
        # a directory of its own: one from before ``drop_tree`` may still be going
        tree = self.session_dir / "baseline" / (f"tree-{number}" if number else "tree")
        index = tree.with_name(f"index-{number}")
        try:
            if tree.exists():
                shutil.rmtree(tree)
            tree.mkdir(parents=True)
            # not `git archive`: it leaves out what .gitattributes marks export-ignore,
            # often the tests
            for args in (
                ["read-tree", self.rev],
                ["checkout-index", "-a", "-q", f"--prefix={tree.as_posix()}/"],
            ):
                done = subprocess.run(
                    ["git", *args],
                    cwd=self.root,
                    env={**os.environ, "GIT_INDEX_FILE": str(index)},
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=120,
                    check=False,
                )
                if done.returncode != 0:
                    raise OSError(f"git {args[0]} failed")
            self._copy_ignored(tree)
        except (OSError, subprocess.TimeoutExpired):
            self.broken = number == self._round
            with contextlib.suppress(OSError):
                shutil.rmtree(tree)
            return None
        finally:
            with contextlib.suppress(OSError):
                index.unlink()
        with self._tree_lock:
            if number == self._round:
                self.tree = tree
                return tree
        shutil.rmtree(tree, ignore_errors=True)
        return None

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

    @staticmethod
    def _note(outcomes: list[str], ids: list[str], seconds: float) -> str:
        groups: dict[str, list[str]] = {}
        for outcome, i in zip(outcomes, ids, strict=True):
            groups.setdefault(outcome, []).append(i)
        if not any(groups.get(k) for k in ("fail", "pass", "absent")):
            return ""

        def names(items: list[str]) -> str:
            shown = ", ".join(items[:10])
            return shown + (f" (+{len(items) - 10} more)" if len(items) > 10 else "")

        lines = [
            f"[KaroX re-ran these failing tests on the code as it was when this session "
            f"started ({seconds:.1f} s):"
        ]
        for kind, label in (
            ("fail", "failed there too"),
            ("pass", "passed there"),
            ("absent", "not found there"),
            ("skip", "skipped there"),
        ):
            if groups.get(kind):
                lines.append(f"{label}: {names(groups[kind])}")
        return "\n".join(lines) + "]"
