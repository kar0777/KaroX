"""final_check: the whole last verification of a change in one call (pytest).

Bench trials reach a working fix as fast as other agents and then spend most of their time
on the final check: the new test, the same test on the original code (``git stash``, run,
``git stash pop``), the related tests, those that failed once more on the original code,
``git status`` - about six test runs, one after another. Here KaroX does the sequence
itself. The original code is the session's snapshot (baseline.py), so the work tree is never
touched, and independent runs go side by side when they are small and the machine has room."""

from __future__ import annotations

import asyncio
import contextlib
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
from karox6.tools.baseline import Baseline, _git, _inside, pytest_options
from karox6.tools.memuse import available_mb, tree_rss_mb
from karox6.tools.proc import ProcessRun
from karox6.tools.shell import shell_env

TIMEOUT_S = 600
ONE_RUN_MB = 350  # a new-test run above this: the rest runs one at a time
TOGETHER_MB = 700  # side by side above this: the original-code run stops and waits
FREE_MB = 2048  # and only with this much memory free
SAMPLE_S = 0.25
TAIL_CHARS = 6000
SHOWN = 10
MAX_IDS = 100  # failing related tests asked about on the original code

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
_NOT_FOUND = re.compile(r"^ERROR: (?:not found: |found no collectors for )(.+)$", re.M)
_SUMMARY = re.compile(r"^=* ?((?:\d+ [a-z]+(?:, )?)+ in [\d.]+s.*?|no tests ran.*?) ?=*$", re.M)
_CANNOT_LOAD = re.compile(r"^E\s+(\w*(?:Error|Exception)\b.*)$", re.M)
_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(\w+)|^class\s+(\w+)", re.M)


@dataclass(slots=True)
class Outcome:
    """One pytest run: ``cases`` maps (classname, name) to ok | bad | skip."""

    seconds: float = 0.0
    code: int | None = None  # None: stopped at the time limit
    text: str = ""
    cases: dict[tuple[str, str], str] = field(default_factory=dict)
    peak_mb: int | None = None
    stopped: bool = False  # by KaroX, to free memory: runs again later

    @property
    def bad(self) -> list[tuple[str, str]]:
        return [k for k, v in self.cases.items() if v == "bad"]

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
        kinds = {child.tag for child in case}
        key = (case.get("classname") or "", case.get("name") or "")
        state = "bad" if kinds & {"failure", "error"} else "skip" if "skipped" in kinds else "ok"
        # a test that passes and then errors in teardown is listed twice
        out[key] = "bad" if "bad" in (state, out.get(key)) else state
    return out


class FinalCheckTool:
    name = "final_check"
    description = (
        "Verify a finished Python change in one call (pytest projects). Give the tests you added "
        "and the existing tests related to the change. It runs the new tests on your change; "
        "when they pass, it runs them on the original code as well (they should fail there) and "
        "the related tests on your change, re-runs related tests that fail on the original code "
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
                "description": f"seconds for the whole check (default {TIMEOUT_S})",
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
        python = _interpreter(str(args.get("python") or "python").strip(), ctx)
        if python is None:
            return ToolResult(
                "Error: python must name an interpreter, e.g. `python`, `.venv/bin/python` or "
                "`uv run python`; run anything else with the shell tool.",
                is_error=True,
            )
        cwd = ctx.resolve(str(args.get("workdir") or "."))
        if not cwd.is_dir():
            return ToolResult(f"Error: no such directory: {cwd}", is_error=True)
        extra = _all_results(_targets(args.get("pytest_args")))
        budget = ctx.wait_cap_s(float(max(10, int(args.get("timeout") or TIMEOUT_S))))
        check = _Check(ctx, python, extra, cwd, time.monotonic() + budget)
        return await check.run(
            [_from_here(t, cwd, ctx) for t in new], [_from_here(t, cwd, ctx) for t in related]
        )


def _targets(raw: Any) -> list[str]:
    return [t for item in raw or [] if (t := str(item).strip())]


def _interpreter(python: str, ctx: ToolContext) -> list[str] | None:
    """The command's words. A relative path becomes absolute: the snapshot has no .venv."""
    path = ctx.resolve(python)
    if _INTERPRETER_FILE.fullmatch(path.name) and path.is_file():
        return [str(path)]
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
    path = ctx.resolve(file)
    if path != Path(file) and not file.startswith("/"):
        return target  # relative already
    if _inside(path, ctx.workspace) is None and _inside(path, cwd) is None:
        return target
    return Path(os.path.relpath(path, cwd)).as_posix() + sep + rest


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
    unknown: bool = False  # failures whose result on the original code is not known
    runs: int = 0
    direct: str | None = None  # the interpreter itself, for runs in the snapshot
    places: list[Path] = field(default_factory=list)  # where pytest may put its rootdir

    @property
    def original(self) -> Baseline | None:
        base = self.ctx.original
        return None if base is None or base.broken else base

    async def run(self, new: list[str], related: list[str]) -> ToolResult:
        started = time.monotonic()
        base = self.original
        self.places = self._target_dirs([*new, *related])
        if new and base is not None and base._extracting is None:  # while the first run goes
            base._extracting = asyncio.ensure_future(asyncio.to_thread(base._extract))
        now = await self._pytest(new, self.cwd) if new else None
        if now is not None and not self._new_now(now):
            return self._result(started)
        before: Outcome | None = None
        rest: Outcome | None = None
        base = self.original  # None once the extraction has failed
        if base is None:
            if related:
                rest = await self._pytest(related, self.cwd)
        else:
            async with base._lock:  # the snapshot holds the new tests meanwhile
                before, rest = await self._rest(base, new, related, now)
        if now is not None:
            self._new_before(now, before, new)
        if rest is not None:
            await self._related(rest)
        await self._changed_files()
        return self._result(started)

    # -- the runs -----------------------------------------------------------------

    async def _rest(
        self, base: Baseline, new: list[str], related: list[str], now: Outcome | None
    ) -> tuple[Outcome | None, Outcome | None]:
        """The new tests on the original code and the related tests on the change."""
        place = await self._snapshot_place(base) if new else None
        if place is None:
            return None, await self._pytest(related, self.cwd) if related else None
        tree, there, env = place
        undo: dict[Path, bytes | None] = {}
        laying = asyncio.ensure_future(asyncio.to_thread(self._lay_tests, base, tree, new, undo))
        try:
            await asyncio.shield(laying)
            if not related:
                return await self._on_original(new, there, env), None
            if not _room(now):
                before = await self._on_original(new, there, env)
                return before, await self._pytest(related, self.cwd)
            together: list[ProcessRun] = []
            first = asyncio.ensure_future(self._on_original(new, there, env, together))
            second = asyncio.ensure_future(self._pytest(related, self.cwd, None, together))
            try:
                before, rest = await asyncio.gather(first, second)
            except BaseException:
                for task in (first, second):
                    task.cancel()
                await asyncio.gather(first, second, return_exceptions=True)
                raise
            if before.stopped:
                before = await self._on_original(new, there, env)
            return before, rest
        finally:
            await _finish(self._restore(laying, undo))

    @staticmethod
    async def _restore(laying: asyncio.Future[None], undo: dict[Path, bytes | None]) -> None:
        await asyncio.gather(laying, return_exceptions=True)  # it still fills ``undo``
        await asyncio.to_thread(_put_back, undo)

    async def _on_original(
        self,
        targets: Sequence[str],
        there: Path,
        env: dict[str, str],
        together: list[ProcessRun] | None = None,
        options: list[str] | None = None,
    ) -> Outcome:
        """A run in the snapshot. One target pytest cannot find there (its file does not
        import) ends the whole run: go on without it."""
        assert self.direct is not None
        left, text, seconds = list(targets), "", 0.0
        while True:
            out = await self._pytest(
                left,
                there,
                env,
                together,
                yields=together is not None,
                python=[self.direct],
                options=options,
            )
            out.text = text = text + out.text
            out.seconds = seconds = seconds + out.seconds
            named = [m.strip().replace("\\", "/") for m in _NOT_FOUND.findall(out.text)]
            keep = [t for t in left if not any(n.endswith(t.removeprefix("./")) for n in named)]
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
        argv += ["--junit-prefix=", f"--junitxml={report.as_posix()}", *targets]
        full = shell_env({**self.ctx.env, **(env or {})})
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
                    await run.kill()
                    break
        except BaseException:
            await run.kill_on_cancel()
            raise
        out.seconds = time.monotonic() - started
        out.text, _ = run.output_text()
        out.code = None if run.killed else run.returncode
        out.cases = read_cases(report)
        with contextlib.suppress(OSError):
            report.unlink()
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
            with contextlib.suppress(OSError):
                undo[dest] = dest.read_bytes() if dest.is_file() else None
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(source.read_bytes())

    # -- the report -----------------------------------------------------------------

    def _target_dirs(self, targets: list[str]) -> list[Path]:
        """Directories between the run directory and the targets, from the repository top:
        a configuration file in one of them moves pytest's rootdir, and the ids, there."""
        base = self.ctx.original
        out: dict[Path, None] = {}
        for target in targets if base is not None else ():
            rel = _inside(self.cwd / target.split("::", 1)[0], base.root) if base else None
            if rel is not None:
                out.update(dict.fromkeys([rel, *rel.parents]))
        return list(out)

    def _id(self, case: tuple[str, str]) -> str:
        """A repository path and test name; of a file that does not load, its path."""
        base = self.ctx.original
        here = _inside(self.cwd, base.root) if base is not None else None
        if base is not None and here is not None:
            classname, name = case if case[0] else (case[1].replace("/", "."), "")
            for place in (here, *self.places):
                found = base._resolve_case(classname.removesuffix(".py"), name, place)
                if found:
                    return found.removesuffix("::")
        return "::".join(p for p in case if p)

    def _names(self, cases: Sequence[tuple[str, str]]) -> str:
        ids = [self._id(c) for c in cases[:SHOWN]]
        more = f" (+{len(cases) - SHOWN} more)" if len(cases) > SHOWN else ""
        return ", ".join(ids) + more

    def _new_now(self, now: Outcome) -> bool:
        """Report the new tests on the change; False when the check ends here."""
        took = f"({now.seconds:.1f} s)"
        if now.code is None:
            self.lines.append(f"New tests: stopped at the time limit {took}.")
        elif now.bad or now.code != 0:
            what = now.count() if now.cases else f"pytest ended with exit code {now.code}"
            self.lines.append(f"New tests on your change: {what} {took}. Nothing else was run.")
        else:
            self.lines.append(f"New tests on your change: {now.count()} {took}.")
            return True
        self.failed = True
        self.tails.append(("new tests", now.text))
        return False

    def _new_before(self, now: Outcome, before: Outcome | None, new: list[str]) -> None:
        label = "New tests on the original code"
        if before is None:
            self.lines.append(f"{label}: not run (no snapshot of the original code).")
            return
        took = f"({before.seconds:.1f} s)"
        if before.code is None:
            self.lines.append(f"{label}: no result within the time limit.")
            return
        passed = [k for k, v in now.cases.items() if v == "ok"]
        there = {k: before.cases.get(k, "missing") for k in passed}
        caught = [k for k in passed if there[k] == "bad"]
        missing = [k for k in passed if there[k] == "missing"]
        skipped = [k for k in passed if there[k] == "skip"]
        same = [k for k in passed if there[k] == "ok"]
        if caught:
            self.lines.append(
                f"{label}: {len(caught)} fail there, so they show the change {took}: "
                f"{self._names(caught)}"
            )
        if missing:
            why = _CANNOT_LOAD.findall(before.text)
            reason = f" ({why[-1][:200]})" if why else ""
            what = "they" if len(missing) == len(passed) else f"{len(missing)}"
            self.lines.append(f"{label}: {what} cannot be loaded or run there{reason} {took}.")
        if skipped:
            self.lines.append(f"{label}: skipped there: {self._names(skipped)}")
        if same and len(same) == len(passed):
            self.lines.append(
                f"{label}: all pass there too, so none of them shows the change {took}."
            )
        elif added := [k for k in same if self._is_added(k, new)]:
            self.lines.append(f"  added, but pass there too: {self._names(added)}")

    def _is_added(self, case: tuple[str, str], new: list[str]) -> bool:
        """A test function that its file did not have when the session started."""
        base = self.original
        path = self._id(case).split("::", 1)[0]
        if base is None or base.tree is None or not path.endswith(".py"):
            return False
        try:
            old = (base.tree / path).read_text("utf-8", "replace")
        except OSError:
            return True
        return case[1].split("[", 1)[0] not in {n for pair in _DEF.findall(old) for n in pair}

    async def _related(self, rest: Outcome) -> None:
        took = f"({rest.seconds:.1f} s)"
        if rest.code is None:
            self.failed = True
            self.lines.append(f"Related tests: stopped at the time limit {took}.")
            self.tails.append(("related tests", rest.text))
            return
        if not rest.cases and rest.code != 0:
            self.failed = True
            self.lines.append(f"Related tests: pytest ended with exit code {rest.code} {took}.")
            self.tails.append(("related tests", rest.text))
            return
        self.lines.append(f"Related tests on your change: {rest.count()} {took}.")
        if not rest.bad:
            return
        ids = {self._id(c): c for c in rest.bad}
        nodes = {i: c for i, c in ids.items() if ".py" in i}
        old = await self._statuses(dict(list(nodes.items())[:MAX_IDS]))
        # not known to fail before: two runs may have disturbed each other, ask again alone
        suspects = [i for i in ids if old.get(i) in ("ok", "skip", "absent")]
        if suspects:
            again = await self._pytest(
                [_rel(i, self) for i in suspects], self.cwd, options=self._plain_options()
            )
            calm = [i for i in suspects if _state(again, ids[i]) == "ok"]
            suspects = [i for i in suspects if i not in calm]
            self._list("  passed when run again on their own (order or timing)", calm)
        self._list("  also failed on the original code", [i for i in ids if old.get(i) == "bad"])
        self._list(
            "  passed on the original code, so your change broke them",
            [i for i in suspects if old[i] == "ok"],
        )
        self._list(
            "  not run on the original code (new, skipped or expected to fail there), fail now",
            [i for i in suspects if old[i] != "ok"],
        )
        open_ = [i for i in ids if old.get(i, "unknown") == "unknown"]
        self._list("  failing, original result unknown", open_)
        self.failed = self.failed or bool(suspects)
        self.unknown = bool(open_)
        if suspects or open_:
            self.tails.append(("related tests", rest.text))

    def _plain_options(self) -> list[str]:
        """For runs that name their tests: without the options that select tests."""
        return pytest_options("pytest " + shlex.join(self.extra)) or []

    def _list(self, label: str, ids: list[str]) -> None:
        if ids:
            more = f" (+{len(ids) - SHOWN} more)" if len(ids) > SHOWN else ""
            self.lines.append(f"{label}: {', '.join(ids[:SHOWN])}{more}")

    async def _statuses(self, nodes: dict[str, tuple[str, str]]) -> dict[str, str]:
        """ok | bad | skip | absent | unknown on the original code, for ids with their cases."""
        base = self.original
        if base is None or not nodes:
            return {}
        key = f"final|{self.cwd}|{self.python}|{shlex.join(self.extra)}"
        async with base._lock:
            todo = [i for i in nodes if (key, i) not in base.results]
            place = await self._snapshot_place(base) if todo else None
            if place is not None:
                tree, there, env = place
                here = []
                for i in todo:
                    file = i.split("::", 1)[0]
                    if (tree / file).is_file():
                        here.append(i)
                    elif file not in base.untracked:  # those are not in the snapshot: no claim
                        base.results[(key, i)] = "absent"
                if here:
                    options = self._plain_options()
                    run = await self._on_original(
                        [_rel(i, self) for i in here], there, env, options=options
                    )
                    gone = [m.strip().replace("\\", "/") for m in _NOT_FOUND.findall(run.text)]
                    for i in here if run.code is not None else ():
                        state = _state(run, nodes[i])
                        if state == "unknown" and any(g.endswith(i) for g in gone):
                            state = "absent"
                        base.results[(key, i)] = state
        return {i: base.results.get((key, i), "unknown") for i in nodes}

    async def _changed_files(self) -> None:
        done = await asyncio.to_thread(_git, self.ctx.workspace, "status", "--short")
        if done is None or done.returncode != 0:
            return
        rows = done.stdout.decode("utf-8", "replace").rstrip().splitlines()
        more = f"\n(+{len(rows) - 40} more)" if len(rows) > 40 else ""
        self.lines.append("Changed files (git status --short):\n" + "\n".join(rows[:40]) + more)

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
        if self.unknown and not self.failed:
            verdict = "incomplete: see the failures with an unknown original result"
        text += f"\n[final_check: {verdict}, {took:.1f} s]"
        good = not self.failed and not self.unknown
        return ToolResult(text, meta={"final_check": good, "seconds": round(took, 1)})


def _rel(node: str, check: _Check) -> str:
    """A repository path as pytest wants it from the directory it runs in."""
    base = check.ctx.original
    assert base is not None
    file, sep, rest = node.partition("::")
    return Path(os.path.relpath(base.root / file, check.cwd)).as_posix() + sep + rest


def _state(run: Outcome, case: tuple[str, str]) -> str:
    """The case's result in ``run``. A file that did not load has no test class: it is
    well when the run got results without reporting it."""
    found = run.cases.get(case)
    if found is None and not case[0]:
        loaded = any(c[0] == case[1] or c[0].startswith(case[1] + ".") for c in run.cases)
        return "ok" if loaded else "unknown"
    return found or "unknown"


def _belongs(path: Path, test: Path) -> bool:
    """Is the changed ``path`` part of the tests around ``test`` (a file or directory)?
    Everything under its tests directory is, and test files and conftest.py next to it or
    above; the rest is the change itself (`django/test/client.py`, `pkg/test_helpers.py`)."""
    parts = test.parts if not test.suffix else test.parts[:-1]
    for name in ("tests", "test", "testing"):
        if name in parts:
            top = Path(*parts[: parts.index(name) + 1])
            if path.is_relative_to(top):
                return True
            break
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


def _room(first: Outcome | None) -> bool:
    """May two test runs go side by side? Only small ones, with memory and cores to spare."""
    if (os.cpu_count() or 1) < 3:
        return False
    free = available_mb()
    if free is None or free < FREE_MB:
        return False
    # a run too short to be sampled is small
    return first is None or first.peak_mb is None or first.peak_mb <= ONE_RUN_MB


def _put_back(undo: dict[Path, bytes | None]) -> None:
    for path, old in undo.items():
        with contextlib.suppress(OSError):
            if old is None:
                path.unlink()
            else:
                path.write_bytes(old)


def changed_paths(base: Baseline) -> list[str]:
    """Files that differ from the session's start: tracked ones and new untracked ones."""
    out: list[str] = []
    for args in (
        ("diff", "--name-only", "-z", base.rev),
        ("ls-files", "-z", "-o", "--exclude-standard"),
    ):
        done = _git(base.root, *args)
        if done is not None and done.returncode == 0:
            out += [raw.decode("utf-8", "replace") for raw in done.stdout.split(b"\0") if raw]
    return [p for p in dict.fromkeys(out) if p not in base.untracked]
