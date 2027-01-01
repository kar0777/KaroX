"""Run pytest once: start it, watch its time and memory, read its results."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import shutil
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from karox6.tools.base import ToolContext
from karox6.tools.baseline import inside
from karox6.tools.finalcheck.outcome import Case, Outcome, read_cases, read_live
from karox6.tools.finalcheck.targets import node_id, not_found
from karox6.tools.memuse import available_mb, tree_rss_mb
from karox6.tools.proc import ProcessRun
from karox6.tools.shell import shell_env

GRACE_S = 15  # for pytest to report what it ran until the time limit
TOGETHER_MB = 700  # side by side above this: the original-code run stops and waits
FREE_MB = 2048  # and only with this much memory free
SAMPLE_S = 0.25
PLUGIN = Path(__file__).parents[1] / "pytest_plugin" / "karox_live_report.py"


def room() -> bool:
    """May two test runs go side by side? With memory and cores to spare; two that turn out
    large are stopped at TOGETHER_MB and run one after the other."""
    free = available_mb()
    return (os.cpu_count() or 1) >= 3 and free is not None and free >= FREE_MB


async def _too_large(run: ProcessRun, together: list[ProcessRun]) -> bool:
    if len(together) < 2:
        return False
    # not of one that has ended: its number may be that of another program by now
    sums = [await asyncio.to_thread(tree_rss_mb, r.pid) for r in together if r.returncode is None]
    others = any(r is not run and r.active for r in together)
    return others and sum(s or 0 for s in sums) > TOGETHER_MB


@dataclass(frozen=True, slots=True)
class How:
    """What sets one run apart from the plain run on the change."""

    env: dict[str, str] = field(default_factory=dict)
    python: list[str] | None = None
    options: list[str] | None = None  # instead of the model's own
    together: list[ProcessRun] | None = None  # the runs going on at the same time
    yields: bool = False  # stops when all of them hold more than TOGETHER_MB


PLAIN = How()


@dataclass(slots=True)
class Runner:
    ctx: ToolContext
    python: list[str]
    extra: list[str]  # pytest options for every run
    cwd: Path
    deadline: float
    latest: float = 0.0  # no run goes on after it
    first: list[str] = field(default_factory=list)  # these targets before the others
    _runs: int = 0
    _now: tuple[Path, Sequence[str]] | None = None  # the latest run on the change
    _live: bool = True  # False once a pytest could not load the plugin

    @property
    def root(self) -> Path:
        """What test ids start from."""
        return self.cwd if self.ctx.original is None else self.ctx.original.root

    def node(self, target: str) -> str:
        return node_id(target, self.cwd, self.root)

    def target(self, node: str) -> str:
        """An id as pytest wants it from the directory it runs in."""
        file, sep, rest = node.partition("::")
        return Path(os.path.relpath(self.root / file, self.cwd)).as_posix() + sep + rest

    async def tolerant(
        self, targets: Sequence[str], cwd: Path, root: Path, how: How = PLAIN
    ) -> Outcome:
        """One target pytest cannot find ends the whole run: go on without it."""
        left, text, seconds = list(targets), "", 0.0
        while True:
            out = await self.pytest(left, cwd, how)
            out.text = text = text + out.text
            out.seconds = seconds = seconds + out.seconds
            gone = not_found(out.text, root)
            keep = [t for t in left if node_id(t, cwd, root) not in gone]
            if out.code != 4 or not keep or len(keep) == len(left):
                return out
            left = keep

    async def pytest(self, targets: Sequence[str], cwd: Path, how: How = PLAIN) -> Outcome:
        if self.deadline - time.monotonic() < 3:
            return Outcome()
        self._runs += 1
        stem = self.ctx.session_dir / "finalcheck" / f"{time.monotonic_ns()}-{self._runs}"
        stem.parent.mkdir(parents=True, exist_ok=True)
        plugged = self._live  # another run may find out first that the plugin cannot load
        if cwd == self.cwd:
            self._now = stem.with_suffix(".live"), targets
        argv, env = self._command(targets, stem, how, plugged)
        started = time.monotonic()
        try:
            run = await ProcessRun.start(
                argv,  # no shell: nothing to quote, the same on every platform
                cwd=cwd,
                env=env,
                log_path=stem.with_suffix(".log"),
                command=shlex.join(argv),
            )
        except OSError as exc:
            return Outcome(code=127, text=str(exc))
        if how.together is not None:
            how.together.append(run)
        out = Outcome()
        try:
            late = await self._watch(run, out, how)
        except BaseException:
            await run.kill_on_cancel()
            raise
        out.seconds = time.monotonic() - started
        out.text, _ = run.output_text()
        out.code = None if run.killed or late else run.returncode
        if run.active:  # a process a test left behind
            await run.kill()
        reported = self._read(out, stem, targets)
        if plugged and not reported and f'Error importing plugin "{PLUGIN.stem}"' in out.text:
            self._live = False
            return await self.pytest(targets, cwd, how)
        return out

    def _command(
        self, targets: Sequence[str], stem: Path, how: How, plugged: bool
    ) -> tuple[list[str], dict[str, str]]:
        argv = [*(how.python or self.python), "-m", "pytest"]
        argv += self.extra if how.options is None else how.options
        argv += ["-q", "-rfE", "-p", "no:cacheprovider", "--continue-on-collection-errors"]
        env = {**self.ctx.env, **how.env}
        if plugged:
            argv += ["-p", PLUGIN.stem]
            paths = {**os.environ, **env}.get("PYTHONPATH")
            env["PYTHONPATH"] = os.pathsep.join(p for p in (paths, str(PLUGIN.parent)) if p)
            env["KAROX_LIVE_REPORT"] = str(stem.with_suffix(".live"))
            places = [target.partition("::") for target in self.first]
            env["KAROX_RUN_FIRST"] = json.dumps(
                [(os.path.realpath(self.cwd / file), rest) for file, _, rest in places]
            )
        argv.append("--maxfail=0")  # the project's own configuration may say -x
        report = stem.with_suffix(".xml").as_posix()
        argv += ["--junit-prefix=", f"--junitxml={report}", *targets]
        full = shell_env(env)
        argv[0] = shutil.which(argv[0], path=full.get("PATH")) or argv[0]
        return argv, full

    async def _watch(self, run: ProcessRun, out: Outcome, how: How) -> bool:
        """Wait for the end of ``run`` or stop it. True: the time limit did."""
        while not await run.wait(min(SAMPLE_S, max(0.05, self.deadline - time.monotonic()))):
            late = self.deadline <= time.monotonic()
            used = await asyncio.to_thread(tree_rss_mb, run.pid)
            if used is not None:
                out.peak_mb = max(out.peak_mb or 0, used)
            out.stopped = how.yields and await _too_large(run, how.together or [])
            if out.stopped or late:
                if not out.stopped:
                    await run.interrupt(max(1.0, min(GRACE_S, self.latest - time.monotonic())))
                await run.kill()
                return not out.stopped
        return False

    def _read(self, out: Outcome, stem: Path, targets: Sequence[str]) -> bool:
        """Fill in the results; whether the plugin wrote any."""
        report, live = stem.with_suffix(".xml"), stem.with_suffix(".live")
        cases, running = read_live(live)
        for case, state in (read_cases(report) or cases).items():
            out.cases[self._id(case, targets)] = state
        if out.code is None:
            out.running = [self._id(case, targets) for case in running]
        for file in (report, live):
            with contextlib.suppress(OSError):
                file.unlink()
        return bool(cases)

    def so_far(self) -> Outcome:
        """The results a run on the change has up to now."""
        out = Outcome()
        if self._now is not None:
            cases, _ = read_live(self._now[0])
            out.cases = {self._id(case, self._now[1]): state for case, state in cases.items()}
        return out

    def _id(self, case: Case, targets: Sequence[str]) -> str:
        """JUnit names a case relative to pytest's rootdir, which a configuration file next
        to the ``targets`` may move: take the file that is one of the targets."""
        wanted = [Path(w.split("::", 1)[0]) for t in targets if (w := self.node(t))]
        here = inside(self.cwd, self.root) or Path()
        places = dict.fromkeys(p for one in (here, *wanted) for p in (one, *one.parents))
        dotted, name = case if case[0] else (case[1].replace("/", ".").removesuffix(".py"), "")
        parts = dotted.split(".")
        found = ""
        for k in range(len(parts), 0, -1):
            for place in places:
                path = place / ("/".join(parts[:k]) + ".py")
                if not (self.root / path).is_file():
                    continue
                full = "::".join(p for p in (path.as_posix(), *parts[k:], name) if p)
                if any(w == path or w in path.parents for w in wanted):
                    return full
                found = found or full
        return found or self._bare_id(case, targets)

    def _bare_id(self, case: Case, targets: Sequence[str]) -> str:
        """Of a file outside the rootdir, named itself, pytest drops the path."""
        bare = "::".join(p for p in (case[0].replace(".", "::"), case[1]) if p)
        same = [n for t in targets if (n := self.node(t)).partition("::")[2] == bare]
        return same[0] if len(same) == 1 else bare
