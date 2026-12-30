"""final_check: the whole last verification of a change in one call (pytest).

Bench trials reach a working fix as fast as other agents and then spend most of their time
on the final check: the new test, the same test on the original code (``git stash``, run,
``git stash pop``), the related tests, those that failed once more on the original code,
``git status`` - about six test runs, one after another. Here KaroX does the sequence
itself. The original code is the session's snapshot (baseline.py), so the work tree is never
touched, and independent runs go side by side when they are small and the machine has room."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import glob
import json
import os
import re
import shlex
import shutil
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from karox6.context.spill import limit_output
from karox6.tools.base import ToolContext, ToolResult
from karox6.tools.baseline import DROP_OPTIONS, TAKES_VALUE, Baseline, _git, _inside
from karox6.tools.files import without_heavy
from karox6.tools.memuse import available_mb, tree_rss_mb
from karox6.tools.proc import ProcessRun
from karox6.tools.shell import shell_env

TIMEOUT_S = 180  # recorded checks above it were whole suites, often run twice
AFTER_S = 60  # for the comparisons with the original code once the time is up
GRACE_S = 15  # for pytest to report what it ran until then
TOGETHER_MB = 700  # side by side above this: the original-code run stops and waits
FREE_MB = 2048  # and only with this much memory free
SAMPLE_S = 0.25
TAIL_CHARS = 6000
SHOWN = 10
# models ran the whole suite again after a bare "passed"
VERIFIED = (
    "The change is verified. Leave the whole suite to CI: run no more tests unless you edit "
    "the code again or the user asked for them."
)
PLUGIN = Path(__file__).with_name("pytest_plugin") / "karox_live_report.py"
MAX_IDS = 100  # failing related tests asked about one by one on the original code

_PYTHON = r"(?:[\w.:~+\\/-]*[\\/])?(?:python|pypy)[\w.]*"
# only options may stand between `run` and the interpreter: `uv run rm x python` runs rm
_LAUNCHER = (
    r"(?:uv|poetry|pdm|hatch|pipenv|rye|pixi|conda|mamba|micromamba) run"
    r"(?: (?:--?(?:group|extra|with|package|project|python|environment|env|name|prefix|p|n|e)"
    r"[ =][\w.:=@/\[\],-]+|--?[\w-]+))* "
)
PYTHON_CMD = re.compile(rf"(?:{_LAUNCHER})?{_PYTHON}")
_INTERPRETER_FILE = re.compile(r"(?:python|pypy)[\w.]*", re.I)
_TEST_FILE = re.compile(r"(?:test_.*|.*_test|tests|conftest)\.py")
# the second: the file is there but does not import
_NOT_FOUND = re.compile(r"^ERROR: (not found:|found no collectors for) (.+)$", re.M)
_SUMMARY = re.compile(r"^=* ?((?:\d+ [a-z]+(?:, )?)+ in [\d.]+s.*?|no tests ran.*?) ?=*$", re.M)
_CANNOT_LOAD = re.compile(r"^E\s+(\w*(?:Error|Exception)\b.*)$", re.M)


@dataclass(slots=True)
class Outcome:
    """One pytest run: ``cases`` maps test ids to ok | bad | skip. An id is the path from
    the repository top level and the test name; of a file that does not load, its path."""

    seconds: float = 0.0
    code: int | None = None  # None: stopped at the time limit
    text: str = ""
    cases: dict[str, str] = field(default_factory=dict)
    peak_mb: int | None = None
    stopped: bool = False  # by KaroX, to free memory: runs again later
    running: list[str] = field(default_factory=list)  # tests without an end at the time limit

    @property
    def bad(self) -> list[str]:
        return [k for k, v in self.cases.items() if v == "bad"]

    def of(self, cases: Sequence[str]) -> str:
        kinds = [self.cases[c] for c in cases]
        names = (("ok", "passed"), ("bad", "failed"), ("skip", "skipped"))
        return ", ".join(f"{kinds.count(k)} {name}" for k, name in names if k in kinds)

    def count(self) -> str:
        found = _SUMMARY.findall(self.text)
        if found:
            return re.sub(r" in [\d.]+s.*", "", found[-1])
        kinds = list(self.cases.values())
        return f"{kinds.count('ok')} passed, {kinds.count('bad')} failed"


def read_cases(path: Path) -> dict[tuple[str, str], str]:
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return {}
    out: dict[tuple[str, str], str] = {}
    for case in root.iter("testcase"):
        if not case.get("name"):
            continue  # it was running when pytest was interrupted: no result
        kinds = {child.tag for child in case}
        key = (case.get("classname") or "", case.get("name") or "")
        state = "bad" if kinds & {"failure", "error"} else "skip" if "skipped" in kinds else "ok"
        # a test that passes and then errors in teardown is listed twice
        out[key] = "bad" if "bad" in (state, out.get(key)) else state
    return out


Case = tuple[str, str]


def read_live(path: Path) -> tuple[dict[Case, str], list[Case]]:
    """What the plugin wrote: cases named as in the JUnit report, the tests without an end."""
    cases: dict[Case, str] = {}
    running: dict[Case, None] = {}  # several under pytest-xdist
    try:
        rows = path.read_text(encoding="ascii", errors="replace").splitlines()
    except OSError:
        return cases, []
    for row in rows:
        try:
            kind, node = json.loads(row)
        except ValueError:
            continue  # killed while writing it
        address, bracket, params = node.partition("[")
        file, *inner = address.split("::")
        names = [file.replace("/", ".").removesuffix(".py"), *inner]
        key = (".".join(names[:-1]), names[-1] + bracket + params)
        if kind == "start":
            running[key] = None
        elif kind == "end":
            running.pop(key, None)
        else:
            cases[key] = "bad" if cases.get(key) == "bad" else kind
    return cases, list(running)


class FinalCheckTool:
    name = "final_check"
    description = (
        "Verify a finished Python change in one call (pytest projects). Give the tests you added "
        "and the existing tests related to the change. It runs all of them on your change and the "
        "new ones on the original code as well (they should fail there), re-runs related tests "
        "that fail on the original code "
        "to tell old failures from new ones, and lists the changed files. Your files are not "
        "touched. Use it instead of separate test runs, `git stash` comparisons and a closing "
        "`git status`; do not repeat its runs afterwards unless you change the code again."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "new_tests": {
                "type": "array",
                "items": {"type": "string"},
                "description": "pytest targets you added or changed: files or node ids "
                "(tests/test_x.py::test_new)",
            },
            "related_tests": {
                "type": "array",
                "items": {"type": "string"},
                "description": "existing pytest files, directories or node ids that cover the "
                "changed code; the narrowest set that would notice a regression",
            },
            "python": {
                "type": "string",
                "description": "how this project runs Python, e.g. .venv/bin/python or "
                "`uv run python` (default: python)",
            },
            "pytest_args": {
                "type": "array",
                "items": {"type": "string"},
                "description": 'extra pytest options for every run, e.g. ["-m", "not slow"]',
            },
            "workdir": {
                "type": "string",
                "description": "directory to run pytest in (default: the working directory)",
            },
            "timeout": {
                "type": "integer",
                "description": f"seconds (default {TIMEOUT_S}); tests that did not run until then "
                "are left out, the others are reported",
            },
        },
        "required": ["new_tests", "related_tests"],
    }
    read_only = False

    async def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        new = _targets(args.get("new_tests"))
        related = _targets(args.get("related_tests"))
        if not new and not related:
            return ToolResult("Error: give new_tests, related_tests or both.", is_error=True)
        cwd = ctx.resolve(str(args.get("workdir") or "."))
        if not cwd.is_dir():
            return ToolResult(f"Error: no such directory: {cwd}", is_error=True)
        python = _interpreter(str(args.get("python") or "python").strip(), ctx, cwd)
        if python is None:
            return ToolResult(
                "Error: python must name an interpreter, e.g. `python`, `.venv/bin/python` or "
                "`uv run python`; run anything else with the shell tool.",
                is_error=True,
            )
        extra = _all_results(_targets(args.get("pytest_args")))
        budget = float(max(10, int(args.get("timeout") or TIMEOUT_S)))
        left = ctx.wait_cap_s(budget + AFTER_S)
        check = _Check(ctx, python, extra, cwd, time.monotonic() + min(budget, left))
        check.latest = time.monotonic() + left
        return await check.run(
            [_from_here(t, cwd, ctx) for t in new], [_from_here(t, cwd, ctx) for t in related]
        )


def _targets(raw: Any) -> list[str]:
    return [t for item in raw or [] if (t := str(item).strip())]


def _interpreter(python: str, ctx: ToolContext, cwd: Path) -> list[str] | None:
    """The command's words. A relative path becomes absolute: the snapshot has no .venv."""
    for path in (Path(os.path.normpath(cwd / python)), ctx.resolve(python)):
        names = [path, path.with_name(f"{path.name}.exe")] if os.name == "nt" else [path]
        for file in names:
            if _INTERPRETER_FILE.fullmatch(file.name) and file.is_file():
                return [str(file)]
    return python.split() if PYTHON_CMD.fullmatch(python) else None


def _all_results(options: list[str]) -> list[str]:
    """Without the options that stop at the first failure: every test needs an outcome."""
    out: list[str] = []
    skip = False
    for option in options:
        if skip or option in ("-x", "--exitfirst", "--maxfail"):
            skip = option == "--maxfail" and not skip
        elif re.fullmatch(r"-[qvsl]*x[qvslx]*", option):
            out += [kept] if (kept := option.replace("x", "")) != "-" else []
        elif not option.startswith("--maxfail="):
            out.append(option)
    return out


def _from_here(target: str, cwd: Path, ctx: ToolContext) -> str:
    """An absolute target as a relative one: run in the snapshot it must mean its copy."""
    file, sep, rest = target.partition("::")
    if not Path(file).is_absolute() and not file.startswith(("/", "~")):
        return target
    path = ctx.resolve(file)
    homes = [ctx.workspace, cwd, *([ctx.original.root] if ctx.original is not None else [])]
    if all(_inside(path, home) is None for home in homes):
        return target
    try:
        return Path(os.path.relpath(path.resolve(), cwd.resolve())).as_posix() + sep + rest
    except ValueError:  # another drive
        return target


def _plain_options(options: list[str]) -> list[str]:
    """For runs that name their tests: without the options that select or report tests."""
    out: list[str] = []
    kept = value = False  # the last option was kept; it waits for its value
    for option in options:
        if value or not option.startswith("-"):
            tests = "test" in option.lower() and Path(option).exists()
            if kept and (value or not tests):  # `--reactor none`
                out.append(option)
            kept = value = False
            continue
        name = option.split("=", 1)[0] if option.startswith("--") else option[:2]
        attached = "=" in option if option.startswith("--") else len(option) > 2
        kept = name not in DROP_OPTIONS
        value = name in TAKES_VALUE and not attached
        if kept:
            out.append(option)
    return out


@dataclass(slots=True)
class _Check:
    ctx: ToolContext
    python: list[str]
    extra: list[str]
    cwd: Path
    deadline: float
    lines: list[str] = field(default_factory=list)
    tails: list[tuple[str, str]] = field(default_factory=list)
    failed: bool = False
    cut: bool = False  # the time limit left tests out
    shown: bool = False  # a new test fails or cannot run on the original code
    related: bool = False  # other tests passed as well
    latest: float = 0.0  # no run goes on after it
    unknown: bool = False  # failures whose result on the original code is not known
    absent: set[str] = field(default_factory=set)  # targets that name no test
    changed: set[str] = field(default_factory=set)  # new tests the change added or edited
    runs: int = 0
    live: bool = True  # False once a pytest could not load the plugin
    direct: str | None = None  # the interpreter itself, for runs in the snapshot

    @property
    def original(self) -> Baseline | None:
        base = self.ctx.original
        return None if base is None or base.broken else base

    async def run(self, new: list[str], related: list[str]) -> ToolResult:
        started = time.monotonic()
        base = self.original
        if self.ctx.broad_runs is not None:
            await asyncio.to_thread(self.ctx.broad_runs.seen, self.ctx)
        new, related = (
            await self._existing(new, "new_tests"),
            await self._existing(related, "related_tests"),
        )
        if not new and not related:
            return self._result(started)
        if new and base is not None:
            base.extract()  # while the first run goes
        before: Outcome | None = None
        if base is None:
            rest = await self._on_change(_merged(new, related, self.cwd))
        else:
            async with base._lock:  # the snapshot holds the new tests meanwhile
                before, rest = await self._runs(base, new, related)
        if rest.code is None:  # the comparisons are small: a little time for them
            self.deadline = max(self.deadline, min(self.latest, time.monotonic() + AFTER_S))
            never = before is None or (before.code is None and not before.seconds)
            if new and never and base is not None:  # not one that used up its time
                async with base._lock:
                    before = await self._before(base, new)
        none = [t for t in (*new, *related) if self._node(t) in self.absent]
        if any(t in none for t in new) or (related and all(t in none for t in related)):
            self.failed = True
        lost = [t for t in new if t not in none and not self._cases_of(rest, [t])]
        extra = None
        if lost and (related or rest.cases) and rest.code in (None, 0, 1, 5):
            # pytest leaves some files out of a wider target (python_files, norecursedirs)
            extra = await self._on_change(lost)
            still = [t for t in lost if not self._cases_of(extra, [t])]
            meant = any("::" in t for t in still) or " deselected" in extra.text
            if extra.code in (0, 1, 5) and len(still) < len(new) and not meant:
                if still:  # a changed base class or helper
                    self.lines.append(f"No tests in: {', '.join(still)}")
            elif not extra.cases:
                self._no_result("New tests", extra)
            elif still and extra.code is not None:
                self.failed = True
                self.lines.append(f"New tests that did not run: {', '.join(still)}")
        now = {t: rest.cases[t] for t in self._cases_of(rest, new)}
        if extra is not None:
            now |= extra.cases
            self._bad_end(extra)
            self.cut = extra.code is None
        if base is not None:  # older tests in a file given as a whole: judged as related ones
            named = self._cases_of(Outcome(cases=now), [t for t in new if "::" in t])
            asked = [i for i in now if now[i] != "skip" and "::" in i]
            self.changed = await asyncio.to_thread(_changed_tests, base, asked)
            for i in asked:
                if now[i] == "bad" and i not in named and i not in self.changed:
                    rest.cases[i] = now.pop(i)
        cut = rest.code is None if extra is None else extra.code is None
        if now:
            self._new_now(now, (extra if extra and extra.bad else rest).text, before, cut)
        if extra and extra.cases and rest.code == 5 and not rest.cases:
            self.lines.append("Related tests: pytest collected none.")
        else:
            await self._related(rest, set(now))
        await self._changed_files()
        return self._result(started)

    async def _existing(self, targets: list[str], what: str) -> list[str]:
        """pytest runs nothing at all when one path is wrong: leave such paths out, say so."""
        gone = [t for t in targets if not (self.cwd / t.split("::", 1)[0]).exists()]
        if gone:
            self.lines.append(f"No such file, left out of {what}: {', '.join(gone)}")
            if what == "new_tests" or len(gone) == len(targets):
                self.failed = True
        return [t for t in targets if t not in gone]

    # -- the runs -----------------------------------------------------------------

    async def _runs(
        self, base: Baseline, new: list[str], related: list[str]
    ) -> tuple[Outcome | None, Outcome]:
        """The new tests on the original code, and all tests on the change in one process."""
        targets = _merged(new, related, self.cwd)
        if not new:
            return None, await self._on_change(targets)
        if not _room():
            rest = await self._on_change(targets)
            # out of time: ``run`` asks later, with a little time added
            return (None if rest.code is None else await self._before(base, new)), rest
        together: list[ProcessRun] = []
        first = asyncio.ensure_future(self._before(base, new, together))
        second = asyncio.ensure_future(self._on_change(targets, together))
        try:
            before, rest = await asyncio.gather(first, second)
        except BaseException:
            for task in (first, second):
                task.cancel()
            await _finish(asyncio.gather(first, second, return_exceptions=True))
            raise
        if before is not None and before.stopped:
            before = await self._before(base, new)
        return before, rest

    async def _before(
        self, base: Baseline, new: list[str], together: list[ProcessRun] | None = None
    ) -> Outcome | None:
        """The new tests, laid over the original code. None: there is no such place."""
        place = await self._snapshot_place(base)
        if place is None:
            return None
        tree = place[0]
        undo: dict[Path, bytes | None] = {}
        laying = asyncio.ensure_future(asyncio.to_thread(self._lay_tests, base, tree, new, undo))
        try:
            await asyncio.shield(laying)
            return await self._on_original(new, place, together)
        finally:
            await _finish(self._restore(laying, undo))

    @staticmethod
    async def _restore(laying: asyncio.Future[None], undo: dict[Path, bytes | None]) -> None:
        await asyncio.gather(laying, return_exceptions=True)  # it still fills ``undo``
        await asyncio.to_thread(_put_back, undo)

    async def _on_original(
        self,
        targets: Sequence[str],
        place: tuple[Path, Path, dict[str, str]],
        together: list[ProcessRun] | None = None,
        options: list[str] | None = None,
    ) -> Outcome:
        """A run in the snapshot."""
        assert self.direct is not None
        tree, there, env = place
        return await self._tolerant(
            targets,
            there,
            tree,
            env=env,
            together=together,
            yields=together is not None,
            python=[self.direct],
            options=options,
        )

    async def _on_change(
        self, targets: Sequence[str], together: list[ProcessRun] | None = None
    ) -> Outcome:
        """A run in the work tree. A test that does not exist is named in the report, one
        whose file does not import has failed."""
        base = self.ctx.original
        root = base.root if base is not None else self.cwd
        out = await self._tolerant(targets, self.cwd, root, together=together)
        gone = _not_found(out.text, root)
        for i, state in gone.items():  # unless pytest reported the file already
            if state == "bad" and i.split("::", 1)[0] not in out.cases:
                out.cases[i] = "bad"
        if out.code == 4 and out.bad:
            out.code = 1
        absent = [i for i, state in gone.items() if state == "absent"]
        if absent:
            self._list("No such test, left out", absent)
            self.absent.update(absent)
            self.failed = self.failed or not out.cases
        return out

    async def _tolerant(self, targets: Sequence[str], cwd: Path, root: Path, **how: Any) -> Outcome:
        """One target pytest cannot find ends the whole run: go on without it."""
        left, text, seconds = list(targets), "", 0.0
        while True:
            out = await self._pytest(left, cwd, **how)
            out.text = text = text + out.text
            out.seconds = seconds = seconds + out.seconds
            gone = _not_found(out.text, root)
            keep = [t for t in left if _node_id(t, cwd, root) not in gone]
            if out.code != 4 or not keep or len(keep) == len(left):
                return out
            left = keep

    async def _pytest(
        self,
        targets: Sequence[str],
        cwd: Path,
        env: dict[str, str] | None = None,
        together: list[ProcessRun] | None = None,
        *,
        yields: bool = False,
        python: list[str] | None = None,
        options: list[str] | None = None,
    ) -> Outcome:
        """One pytest run. ``together``: runs going on at the same time; the one that
        ``yields`` stops when all of them hold more than TOGETHER_MB."""
        budget = self.deadline - time.monotonic()
        if budget < 3:
            return Outcome()
        self.runs += 1
        stem = self.ctx.session_dir / "finalcheck" / f"{time.monotonic_ns()}-{self.runs}"
        stem.parent.mkdir(parents=True, exist_ok=True)
        report = stem.with_suffix(".xml")
        argv = [*(python or self.python), "-m", "pytest"]
        argv += self.extra if options is None else options
        argv += ["-q", "-rfE", "-p", "no:cacheprovider", "--continue-on-collection-errors"]
        more = dict(env or {})
        live = stem.with_suffix(".live")
        plugged = self.live  # another run may find out first that the plugin cannot load
        if plugged:
            argv += ["-p", PLUGIN.stem]
            paths = {**os.environ, **self.ctx.env, **more}.get("PYTHONPATH")
            more["PYTHONPATH"] = os.pathsep.join(p for p in (paths, str(PLUGIN.parent)) if p)
            more["KAROX_LIVE_REPORT"] = str(live)
        argv.append("--maxfail=0")  # the project's own configuration may say -x
        argv += ["--junit-prefix=", f"--junitxml={report.as_posix()}", *targets]
        full = shell_env({**self.ctx.env, **more})
        argv[0] = shutil.which(argv[0], path=full.get("PATH")) or argv[0]
        started = time.monotonic()
        try:
            run = await ProcessRun.start(
                argv,  # no shell: nothing to quote, the same on every platform
                cwd=cwd,
                env=full,
                log_path=stem.with_suffix(".log"),
                command=shlex.join(argv),
            )
        except OSError as exc:
            return Outcome(code=127, text=str(exc))
        if together is not None:
            together.append(run)
        out = Outcome()
        late = False
        try:
            while not await run.wait(min(SAMPLE_S, max(0.05, budget))):
                budget = self.deadline - time.monotonic()
                used = await asyncio.to_thread(tree_rss_mb, run.pid)
                if used is not None:
                    out.peak_mb = max(out.peak_mb or 0, used)
                if yields and together and len(together) > 1:
                    sums = [await asyncio.to_thread(tree_rss_mb, r.pid) for r in together]
                    out.stopped = sum(s or 0 for s in sums) > TOGETHER_MB and any(
                        r is not run and r.active for r in together
                    )
                if out.stopped or budget <= 0:
                    late = not out.stopped
                    if late:
                        await run.interrupt(max(1.0, min(GRACE_S, self.latest - time.monotonic())))
                    await run.kill()
                    break
        except BaseException:
            await run.kill_on_cancel()
            raise
        out.seconds = time.monotonic() - started
        out.text, _ = run.output_text()
        out.code = None if run.killed or late else run.returncode
        if run.active:  # a process a test left behind
            await run.kill()
        cases, running = read_live(live)
        for case, state in (read_cases(report) or cases).items():
            out.cases[self._id(case, targets)] = state
        if out.code is None:
            out.running = [self._id(case, targets) for case in running]
        for file in (report, live):
            with contextlib.suppress(OSError):
                file.unlink()
        if plugged and not cases and f'Error importing plugin "{PLUGIN.stem}"' in out.text:
            self.live = False
            return await self._pytest(
                targets,
                cwd,
                env,
                together,
                yields=yields,
                python=python,
                options=options,
            )
        return out

    # -- the original code ----------------------------------------------------------

    async def _snapshot_place(self, base: Baseline) -> tuple[Path, Path, dict[str, str]] | None:
        here = _inside(self.cwd, base.root)
        if here is None:
            return None
        self.direct = self.direct or await self._direct_python()
        if self.direct is None:
            return None
        ready = await base._prepare(self.direct, self.ctx.env, self.deadline)
        if ready is None:
            return None
        tree, paths = ready
        there = tree / here
        if not there.is_dir():
            return None
        return tree, there, {"PYTHONPATH": base._pythonpath(paths, self.ctx.env)}

    async def _direct_python(self) -> str | None:
        """`uv run python` in the snapshot would build an environment for it: ask once, in
        the project, which interpreter that is."""
        if len(self.python) == 1:
            return self.python[0].replace("\\", "/")
        argv = [*self.python, "-c", "import sys; print(sys.executable)"]
        env = shell_env(self.ctx.env)
        argv[0] = shutil.which(argv[0], path=env.get("PATH")) or argv[0]
        log = self.ctx.session_dir / "finalcheck" / f"python-{time.monotonic_ns()}.log"
        try:
            run = await ProcessRun.start(
                argv, cwd=self.cwd, env=env, log_path=log, command=shlex.join(argv)
            )
        except OSError:
            return None
        try:
            done = await run.wait(max(1.0, min(60.0, self.deadline - time.monotonic())))
        except BaseException:
            await run.kill_on_cancel()
            raise
        if not done:
            await run.kill()
            return None
        rows = run.output_text()[0].strip().splitlines()
        return rows[-1].strip().replace("\\", "/") if rows and run.returncode == 0 else None

    def _lay_tests(
        self, base: Baseline, tree: Path, new: list[str], undo: dict[Path, bytes | None]
    ) -> None:
        """Copy the new tests and the changed files that belong to them into the snapshot.
        ``undo``: what to put back, the snapshot serves the rest of the session too."""
        named = []
        for target in new:
            path = self.cwd / target.split("::", 1)[0]
            rel = _inside(path, base.root) if path.exists() else None
            if rel is not None:
                named.append(rel)
        names = [r.as_posix() for r in named if (base.root / r).is_file()]
        names += [p for p in changed_paths(base) if any(_belongs(Path(p), r) for r in named)]
        for name in dict.fromkeys(names):
            source, dest = base.root / name, tree / name
            if not source.is_file():
                continue  # a deleted test stays: it is not among the new ones
            if _inside(dest, tree) is None:
                continue  # a link that leads out of the snapshot
            with contextlib.suppress(OSError):
                undo[dest] = dest.read_bytes() if dest.is_file() else None
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(source.read_bytes())
                _forget_compiled(dest)

    # -- the report -----------------------------------------------------------------

    def _id(self, case: tuple[str, str], targets: Sequence[str]) -> str:
        """JUnit names a case relative to pytest's rootdir, which a configuration file next
        to the ``targets`` may move: take the file that is one of the targets."""
        base = self.ctx.original
        root = base.root if base is not None else self.cwd
        here = _inside(self.cwd, root) or Path()
        wanted = [Path(w.split("::", 1)[0]) for t in targets if (w := _node_id(t, self.cwd, root))]
        places = [here, *here.parents]
        for path in wanted:
            places += [path, *path.parents]
        dotted, name = case if case[0] else (case[1].replace("/", ".").removesuffix(".py"), "")
        parts = dotted.split(".")
        found = ""
        for k in range(len(parts), 0, -1):
            for place in dict.fromkeys(places):
                path = place / ("/".join(parts[:k]) + ".py")
                if not (root / path).is_file():
                    continue
                full = "::".join(p for p in (path.as_posix(), *parts[k:], name) if p)
                if any(w == path or w in path.parents for w in wanted):
                    return full
                found = found or full
        if not found:  # a file outside the rootdir, named itself: pytest drops its path
            bare = "::".join(p for p in (case[0].replace(".", "::"), case[1]) if p)
            nodes = [_node_id(t, self.cwd, root) for t in targets]
            same = [n for n in nodes if n.partition("::")[2] == bare]
            found = same[0] if len(same) == 1 else bare
        return found

    def _names(self, cases: Sequence[str]) -> str:
        more = f" (+{len(cases) - SHOWN} more)" if len(cases) > SHOWN else ""
        return ", ".join(cases[:SHOWN]) + more

    def _node(self, target: str) -> str:
        base = self.ctx.original
        return _node_id(target, self.cwd, base.root if base is not None else self.cwd)

    def _cases_of(self, run: Outcome, targets: list[str]) -> list[str]:
        """The cases of ``run`` that belong to ``targets``."""
        wanted = [w for t in targets if (w := self._node(t))]
        return [
            i
            for i in run.cases
            if any(
                # a file that does not load is reported as such, not by its tests
                w in (".", i)
                or i.startswith((f"{w}::", f"{w}[", f"{w}/"))
                or w.startswith(f"{i}::")
                for w in wanted
            )
        ]

    def _new_now(self, now: dict[str, str], text: str, before: Outcome | None, cut: bool) -> None:
        until = ", stopped at the time limit: some may not have run" if cut else ""
        self.lines.append(f"New tests on your change: {Outcome(cases=now).of(list(now))}{until}.")
        if "bad" in now.values():
            self.failed = True
            self.tails.append(("tests on your change", text))
        passed = [i for i, state in now.items() if state == "ok"]
        if passed:
            self._new_before(passed, before)

    def _bad_end(self, run: Outcome) -> None:
        """pytest itself failed (a coverage limit, a hook, a crash), whatever the tests did."""
        if run.cases and run.code not in (None, 0, 5) and (run.code != 1 or not run.bad):
            self.failed = True
            self.lines.append(
                f"pytest ended with exit code {run.code}, not because of a failing test."
            )
            self.tails.append(("pytest run", run.text))

    def _no_result(self, label: str, run: Outcome) -> None:
        self.failed = True
        took = f"({run.seconds:.1f} s)"
        if run.code is None:
            self.lines.append(f"{label}: stopped at the time limit {took}.")
        else:
            self.lines.append(f"{label}: pytest ended with exit code {run.code} {took}.")
        self.tails.append((label.lower(), run.text))

    def _new_before(self, passed: list[str], before: Outcome | None) -> None:
        label = "New tests on the original code"
        if before is None:
            self.lines.append(f"{label}: not run (no snapshot of the original code).")
            return
        took = f"({before.seconds:.1f} s)"
        if before.code is None:
            self.lines.append(f"{label}: no result within the time limit.")
            return
        there = {k: before.cases.get(k, "missing") for k in passed}
        caught = [k for k in passed if there[k] == "bad"]
        missing = [k for k in passed if there[k] == "missing"]
        skipped = [k for k in passed if there[k] == "skip"]
        same = [k for k in passed if there[k] == "ok"]
        why = _CANNOT_LOAD.findall(before.text)
        # a file that does not load, or a conftest.py: not a pytest that never started
        broken = {i.partition("::")[0] for i in before.bad if "::" not in i}
        broken |= {
            t.strip().partition("::")[0]
            for k, t in _NOT_FOUND.findall(before.text)
            if k != "not found:"
        }
        unloaded = bool(missing) and bool(why) and (bool(broken) or not before.cases)
        self.shown = bool(caught) or unloaded
        if caught:
            self.lines.append(
                f"{label}: {len(caught)} fail there, so they show the change {took}: "
                f"{self._names(caught)}"
            )
        what = "they" if len(missing) == len(passed) else f"{len(missing)}"
        if unloaded:
            reason = f" ({why[-1][:200]})"
            self.lines.append(f"{label}: {what} cannot be loaded or run there{reason} {took}.")
        elif missing:
            end = f", pytest ended with exit code {before.code}" if not before.cases else ""
            self.lines.append(f"{label}: {what} gave no result there{end} {took}.")
        if skipped:
            self.lines.append(f"{label}: skipped there: {self._names(skipped)}")
        if same and len(same) == len(passed):
            self.lines.append(
                f"{label}: all pass there too, so none of them shows the change {took}."
            )
        elif added := [k for k in same if k in self.changed]:
            self.lines.append(f"  added or changed, but pass there too: {self._names(added)}")

    async def _related(self, rest: Outcome, new: set[str]) -> None:
        """``new``: the cases of the new tests in the same run, reported already."""
        if not rest.cases and rest.code != 0:
            self._no_result("Tests on your change", rest)
            return
        self.related = any(v == "ok" and i not in new for i, v in rest.cases.items())
        label = "All tests on your change" if new else "Related tests on your change"
        until = ""
        if rest.code is None:
            until = ", stopped at the time limit: the tests after that did not run"
        self.cut = self.cut or rest.code is None
        self.lines.append(f"{label}: {rest.count()} ({rest.seconds:.1f} s{until}).")
        if rest.running:
            await self._unended(rest.running)
        self._bad_end(rest)
        ids = [i for i in rest.bad if i not in new]
        if not ids:
            return
        old = await self._statuses([i for i in ids if ".py" in i])
        # not known to fail before: two runs may have disturbed each other, ask again alone
        suspects = [i for i in ids if old.get(i) in ("ok", "skip", "absent")]
        if suspects:
            again = await self._pytest(
                [_rel(i, self) for i in suspects],
                self.cwd,
                options=_plain_options(self.extra),
            )
            files = [i for i in suspects if "::" not in i and _state(again, i) == "ok"]
            inner = [i for i in again.bad if "::" in i and i.partition("::")[0] in files]
            if inner:  # the file loads on its own, but tests in it fail
                more = await self._statuses(inner)
                old |= {i: more.get(i, "unknown") for i in inner}
                ids += inner
                suspects += [i for i in inner if old[i] in ("ok", "skip", "absent")]
            # of a file some tests may not have run
            late = [
                i
                for i in suspects
                if again.code is None
                and _state(again, i) in (("unknown",) if "::" in i else ("unknown", "ok", "skip"))
            ]
            sure = [i for i in suspects if i not in late]
            calm = [i for i in sure if _state(again, i) == "ok"]
            quiet = [i for i in sure if _state(again, i) == "skip" == old.get(i)]
            suspects = [i for i in suspects if i not in (*calm, *quiet, *late)]
            self._list("  passed when run again on their own (order or timing)", calm)
            self._list(
                "  fail only together with other tests (skipped alone, as on the original code), "
                "original result unknown",
                quiet,
            )
            self._list(
                "  passed on a copy of the original code, no time to run them again on your change "
                "(flaky, or your change broke them)",
                [i for i in late if old[i] == "ok"],
            )
            open_ = [i for i in late if old[i] != "ok"]
            self._list("  fail, new or skipped on the original code, no time to run again", open_)
            self.unknown = bool(quiet or late)
        known = [i for i in ids if old.get(i) == "bad"]
        # the "1 error" of the counts: without its name models ran the tests again to find it
        self._list(
            "  cannot be loaded, neither on the original code", [i for i in known if "::" not in i]
        )
        self._list("  also failed on the original code", [i for i in known if "::" in i])
        self._list(
            "  passed on a copy of the original code, so your change probably broke them",
            [i for i in suspects if old[i] == "ok"],
        )
        self._list(
            "  not run on the original code (new, skipped or expected to fail there), fail now",
            [i for i in suspects if old[i] != "ok"],
        )
        open_ = [i for i in ids if old.get(i, "unknown") == "unknown"]
        self._list("  failing, original result unknown", open_)
        self.failed = self.failed or bool(suspects)
        self.unknown = self.unknown or bool(open_)
        if (suspects or self.unknown) and not self.tails:
            self.tails.append(("tests on your change", rest.text))

    async def _unended(self, ids: list[str]) -> None:
        """Tests that were running at the time limit: slow ones, or ones the change hangs?"""
        self._list("  running when it was stopped", ids)
        started = time.monotonic()
        old = await self._statuses(ids)
        took = time.monotonic() - started
        fine = [i for i in ids if old.get(i) == "ok"]
        if not fine:
            return
        until, self.deadline = (
            self.deadline,
            min(self.deadline, time.monotonic() + max(10.0, 3 * took)),
        )
        again = await self._pytest(
            [_rel(i, self) for i in fine], self.cwd, options=_plain_options(self.extra)
        )
        self.deadline = until
        hang = again.code is None and again.seconds > 2 * took
        stuck = [i for i in fine if i in again.bad or (hang and i in again.running)]
        self._list(
            f"  pass on a copy of the original code (in {took:.0f} s at most), but on your "
            f"change fail or do not end (alone, {again.seconds:.0f} s)",
            stuck,
        )
        self.failed = self.failed or bool(stuck)

    def _list(self, label: str, ids: list[str]) -> None:
        if ids:
            more = f" (+{len(ids) - SHOWN} more)" if len(ids) > SHOWN else ""
            self.lines.append(f"{label}: {', '.join(ids[:SHOWN])}{more}")

    async def _statuses(self, ids: list[str]) -> dict[str, str]:
        """ok | bad | skip | absent | unknown on the original code."""
        base = self.original
        if base is None or not ids:
            return {}
        key = f"final|{self.cwd}|{self.python}|{shlex.join(self.extra)}"
        async with base._lock:
            todo = [i for i in ids if (key, i) not in base.results]
            place = await self._snapshot_place(base) if todo else None
            if place is not None:
                tree = place[0]
                here = []
                for i in todo:
                    file = i.split("::", 1)[0]
                    if (tree / file).is_file():
                        here.append(i)
                    elif file not in base.untracked:  # those are not in the snapshot: no claim
                        base.results[(key, i)] = "absent"
                if here:
                    options = _plain_options(self.extra)
                    asked = here
                    whole = len(here) > MAX_IDS  # too many to name: their files
                    if whole:
                        asked = list(dict.fromkeys(i.partition("::")[0] for i in here))[:MAX_IDS]
                        here = [i for i in here if i.partition("::")[0] in asked]
                    run = await self._on_original(
                        [_rel(i, self) for i in asked], place, options=options
                    )
                    gone = _not_found(run.text, tree)
                    for i in here:
                        state = _state(run, i)
                        state = gone.get(i, state) if state == "unknown" else state
                        complete = run.code in (0, 1) and " deselected" not in run.text
                        if whole and state == "unknown" and complete:
                            file = i.partition("::")[0]
                            loaded = gone.get(file) or _state(run, file)
                            state = {"ok": "absent", "skip": "absent"}.get(loaded, loaded)
                        # nothing to remember when the time limit came first: it may be asked again
                        if state != "unknown" or run.code is not None:
                            base.results[(key, i)] = state
        return {i: base.results.get((key, i), "unknown") for i in ids}

    async def _changed_files(self) -> None:
        done = await asyncio.to_thread(_git, self.ctx.workspace, "status", "--short")
        if done is None or done.returncode != 0:
            return
        rows = done.stdout.decode("utf-8", "replace").rstrip().splitlines()
        more = f"\n(+{len(rows) - 40} more)" if len(rows) > 40 else ""
        self.lines.append("Changed files (git status --short):\n" + "\n".join(rows[:40]) + more)

    def _verified(self) -> bool:
        clean = not (self.failed or self.cut or self.unknown)
        return clean and self.shown and self.related

    def _result(self, started: float) -> ToolResult:
        text = "\n".join(self.lines)
        for label, tail in self.tails:
            shown, _ = limit_output(
                tail.strip(),
                spill_dir=self.ctx.spill_dir,
                name="final_check",
                max_chars=TAIL_CHARS,
                head_ratio=0.2,
            )
            text += f"\n\nOutput of the {label}:\n{shown}"
        took = time.monotonic() - started
        verdict = "FAILED" if self.failed else "passed"
        if self.cut and not self.failed:
            verdict = "passed as far as it ran"
        if self.unknown and not self.failed:
            verdict = "incomplete: see the failures with an unknown original result"
        text += f"\n[final_check: {verdict}, {took:.1f} s"
        text += f". {VERIFIED}]" if self._verified() else "]"
        good = not self.failed and not self.unknown
        return ToolResult(text, meta={"final_check": good, "seconds": round(took, 1)})


def _rel(node: str, check: _Check) -> str:
    """A repository path as pytest wants it from the directory it runs in."""
    base = check.ctx.original
    assert base is not None
    file, sep, rest = node.partition("::")
    return Path(os.path.relpath(base.root / file, check.cwd)).as_posix() + sep + rest


def _state(run: Outcome, i: str) -> str:
    """The test's result in ``run``. A file that did not load was reported under its path:
    it is well when the run got results from it."""
    if i not in run.cases and "::" not in i:
        kinds = {v for c, v in run.cases.items() if c.startswith(f"{i}::")}
        return "unknown" if not kinds else "skip" if kinds == {"skip"} else "ok"
    return run.cases.get(i, "unknown")


def _changed_tests(base: Baseline, cases: list[str]) -> set[str]:
    """The ``cases`` whose test function the session's start did not have, or not like this."""
    sources: dict[str, tuple[_Source, _Source] | None] = {}
    out = set()
    for case in cases:
        path, _, rest = case.partition("::")
        if path not in sources:
            sources[path] = None
            done = _git(base.root, "show", f"{base.rev}:{path}")
            if done is not None and done.returncode == 0:
                with contextlib.suppress(OSError, SyntaxError, ValueError):
                    now = (base.root / path).read_bytes()
                    sources[path] = _Source(done.stdout), _Source(now)
        both = sources[path]
        if both is None:  # a new file, or one that did not parse
            out.add(case)
            continue
        old, new = both
        name = rest.split("[", 1)[0]
        owner, _, test = name.rpartition("::")
        if name in new.functions or owner not in new.classes:
            same = old.functions.get(name) == new.functions.get(name)
        else:  # inherited: what its classes in this file say, or the files they come from
            same = name not in old.functions
            above = new.above(owner)
            same = same and all(old.frames.get(c) == new.frames[c] for c in above)
            names = [n for c in above if (n := f"{c}::{test}") in new.functions]
            same = same and all(old.functions.get(n) == new.functions[n] for n in names)
            same = same and (bool(names) or not _defined_in_a_change(base, test, path))
        if not same:
            out.add(case)
    return out


def _defined_in_a_change(base: Baseline, test: str, but: str) -> bool:
    """Does another file the change touched define ``test``?"""
    pattern = re.compile(rf"^\s+(?:async\s+)?def\s+{re.escape(test)}\b", re.M)
    for name in changed_paths(base):
        if name.endswith(".py") and name != but:
            with contextlib.suppress(OSError):
                if pattern.search((base.root / name).read_text("utf-8", "replace")):
                    return True
    return False


def _no_frame(node: ast.stmt) -> bool:
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return node.name.startswith("test")
    # a docstring, or the `pass` of a class that had no tests yet
    return isinstance(node, ast.Pass) or (
        isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    )


class _Source:
    """The functions and classes of a file by name (``Class::test``) and what they say,
    without comments and layout. A class without its tests is its frame."""

    def __init__(self, source: bytes) -> None:
        self.functions: dict[str, str] = {}
        self.frames: dict[str, str] = {}
        self.classes: dict[str, list[str]] = {}  # and the names of their bases
        self._read(ast.parse(source), "")

    def _read(self, node: ast.AST, inside: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                self.functions[inside + child.name] = ast.dump(child)
            elif isinstance(child, ast.ClassDef):
                name = inside + child.name
                self.classes[name] = [b.id for b in child.bases if isinstance(b, ast.Name)]
                self._read(child, f"{name}::")
                child.body = [c for c in child.body if not _no_frame(c)]
                self.frames[name] = ast.dump(child)
            elif isinstance(child, ast.If | ast.Try | ast.With):
                self._read(child, inside)

    def above(self, name: str) -> list[str]:
        """The class and those it inherits from in this file."""
        out = [name]
        for one in out:
            out += [b for b in self.classes.get(one, []) if b in self.classes and b not in out]
        return out


def _node_id(target: str, cwd: Path, root: Path) -> str:
    """A pytest target given in ``cwd`` as an id from ``root``; "" when it lies outside."""
    file, sep, rest = target.partition("::")
    rel = _inside(cwd / file, root)
    return "" if rel is None else rel.as_posix() + sep + rest


def _not_found(text: str, tree: Path) -> dict[str, str]:
    """Ids pytest could not collect: absent, or bad where the file does not import."""
    out = {}
    for kind, target in _NOT_FOUND.findall(text):
        found = _node_id(target.strip(), tree, tree)
        if found:
            out[found] = "absent" if kind == "not found:" else "bad"
    return out


def _belongs(path: Path, test: Path) -> bool:
    """Is the changed ``path`` part of the tests around ``test`` (a file or directory)?
    Everything under its tests directory is, and test files and conftest.py next to it or
    above; the rest is the change itself (`django/test/client.py`, `pkg/test_helpers.py`)."""
    parts = test.parts if not test.suffix else test.parts[:-1]
    # `test` and `testing` inside a package are often code of the project
    top = parts.index("tests") + 1 if "tests" in parts else 0
    if not top and parts and parts[0] in ("test", "testing"):
        top = 1
    if top and path.is_relative_to(Path(*parts[:top])):
        return True
    if path.name == "conftest.py":
        return Path(*parts).is_relative_to(path.parent)
    return path.parent == Path(*parts) and _TEST_FILE.fullmatch(path.name) is not None


async def _finish(work: Any) -> None:
    """Run to the end even when the caller is cancelled meanwhile, then pass that on."""
    task = asyncio.ensure_future(work)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    if cancelled is not None:
        raise cancelled


def _usual(file: Path) -> bool:
    """Would pytest find ``file`` by itself when it is given the directory?"""
    return file.suffix != ".py" or _TEST_FILE.fullmatch(file.name) is not None


def _merged(new: list[str], related: list[str], cwd: Path) -> list[str]:
    """All targets once: a test named twice (its id and its directory) would run twice."""

    def place(target: str) -> tuple[Path, str]:
        file, _, rest = target.partition("::")
        return Path(os.path.normpath(cwd / file)), rest

    out: list[str] = []
    todo = list(dict.fromkeys([*new, *related]))
    for i, target in enumerate(todo):
        file, rest = place(target)
        for j, other in enumerate(todo):
            wide, inner = place(other)
            if i == j or (wide == file and inner == rest and i < j):
                continue
            if file == wide:
                if not inner or rest == inner or rest.startswith((f"{inner}::", f"{inner}[")):
                    break
            elif not inner and wide in file.parents and _usual(file):
                break
        else:
            out.append(target)
    return out


def _room() -> bool:
    """May two test runs go side by side? With memory and cores to spare; two that turn out
    large are stopped at TOGETHER_MB and run one after the other."""
    free = available_mb()
    return (os.cpu_count() or 1) >= 3 and free is not None and free >= FREE_MB


def _put_back(undo: dict[Path, bytes | None]) -> None:
    for path, old in undo.items():
        with contextlib.suppress(OSError):
            if old is None:
                path.unlink()
            else:
                path.write_bytes(old)
        _forget_compiled(path)


def _forget_compiled(path: Path) -> None:
    """Python tells versions of a file by size and full second: both may be the same."""
    cache = path.parent / "__pycache__"
    if path.suffix == ".py" and cache.is_dir():
        for file in cache.glob(f"{glob.escape(path.stem)}.*.pyc"):
            with contextlib.suppress(OSError):
                file.unlink()


def has_pytest(workspace: Path) -> bool:
    """Is there anything to run final_check on? Elsewhere the tool would only cost tokens."""
    marks = ("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini", "conftest.py")
    if any((workspace / name).is_file() for name in marks):
        return True
    done = _git(workspace, "ls-files", "--", "*test_*.py", "*_test.py", "*conftest.py", timeout=5)
    return done is not None and done.returncode == 0 and bool(done.stdout)


def changed_paths(base: Baseline) -> list[str]:
    """Files that differ from the session's start: tracked ones and new untracked ones."""
    out: list[str] = []
    for args in (
        ("diff", "--name-only", "-z", base.rev),
        ("ls-files", "-z", "-o", "--exclude-standard", *without_heavy(base.root)),
    ):
        done = _git(base.root, *args)
        if done is not None and done.returncode == 0:
            out += [raw.decode("utf-8", "replace") for raw in done.stdout.split(b"\0") if raw]
    return [p for p in dict.fromkeys(out) if p not in base.untracked]
