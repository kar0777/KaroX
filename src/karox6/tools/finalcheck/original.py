"""Tests on the original code: the session's snapshot, so the work tree is never touched."""

from __future__ import annotations

import asyncio
import contextlib
import glob
import shlex
import shutil
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from karox6.tools.baseline import Baseline, inside
from karox6.tools.finalcheck.changed import changed_paths
from karox6.tools.finalcheck.outcome import Outcome
from karox6.tools.finalcheck.runner import How, Runner
from karox6.tools.finalcheck.targets import belongs, not_found, plain_options
from karox6.tools.proc import ProcessRun
from karox6.tools.shell import shell_env

MAX_IDS = 100  # failing related tests asked about one by one

Undo = dict[Path, bytes | None]  # what to put back; None: there was no such file


class Place(NamedTuple):
    tree: Path  # the snapshot's top
    cwd: Path
    env: dict[str, str]


@dataclass(slots=True)
class OriginalCode:
    runner: Runner
    _python: str | None = None  # the interpreter itself

    @property
    def base(self) -> Baseline | None:
        base = self.runner.ctx.original
        return None if base is None or base.broken else base

    async def place(self) -> Place | None:
        base, runner = self.base, self.runner
        if base is None or (here := inside(runner.cwd, base.root)) is None:
            return None
        self._python = self._python or await self._interpreter()
        if self._python is None:
            return None
        ready = await base._prepare(self._python, runner.ctx.env, runner.deadline)
        if ready is None:
            return None
        tree, paths = ready
        cwd = tree / here
        env = {"PYTHONPATH": base._pythonpath(paths, runner.ctx.env)}
        return Place(tree, cwd, env) if cwd.is_dir() else None

    async def _interpreter(self) -> str | None:
        """`uv run python` in the snapshot would build an environment for it: ask once, in
        the project, which interpreter that is."""
        runner = self.runner
        if len(runner.python) == 1:
            return runner.python[0].replace("\\", "/")
        argv = [*runner.python, "-c", "import sys; print(sys.executable)"]
        env = shell_env(runner.ctx.env)
        argv[0] = shutil.which(argv[0], path=env.get("PATH")) or argv[0]
        log = runner.ctx.session_dir / "finalcheck" / f"python-{time.monotonic_ns()}.log"
        try:
            run = await ProcessRun.start(
                argv, cwd=runner.cwd, env=env, log_path=log, command=shlex.join(argv)
            )
        except OSError:
            return None
        try:
            done = await run.wait(max(1.0, min(60.0, runner.deadline - time.monotonic())))
        except BaseException:
            await run.kill_on_cancel()
            raise
        if not done:
            await run.kill()
            return None
        rows = run.output_text()[0].strip().splitlines()
        return rows[-1].strip().replace("\\", "/") if rows and run.returncode == 0 else None

    async def run(
        self,
        targets: Sequence[str],
        place: Place,
        *,
        together: list[ProcessRun] | None = None,
        options: list[str] | None = None,
    ) -> Outcome:
        assert self._python is not None
        how = How(place.env, [self._python], options, together, yields=together is not None)
        return await self.runner.tolerant(targets, place.cwd, place.tree, how)

    # -- the new tests -------------------------------------------------------------------

    async def with_tests(
        self, new: list[str], together: list[ProcessRun] | None = None
    ) -> Outcome | None:
        """The new tests, laid over the original code. None: there is no such place."""
        place = await self.place()
        if place is None:
            return None
        undo: Undo = {}
        laying = asyncio.ensure_future(asyncio.to_thread(self.lay_tests, place.tree, new, undo))
        try:
            await asyncio.shield(laying)
            return await self.run(new, place, together=together)
        finally:
            await finish(_restore(laying, undo))

    def lay_tests(self, tree: Path, new: list[str], undo: Undo) -> None:
        """Copy the new tests and the changed files that belong to them into the snapshot.
        ``undo``: the snapshot serves the rest of the session too."""
        base = self.runner.ctx.original
        assert base is not None
        named = []
        for target in new:
            path = self.runner.cwd / target.split("::", 1)[0]
            rel = inside(path, base.root) if path.exists() else None
            if rel is not None:
                named.append(rel)
        names = [r.as_posix() for r in named if (base.root / r).is_file()]
        names += [p for p in changed_paths(base) if any(belongs(Path(p), r) for r in named)]
        for name in dict.fromkeys(names):
            source, dest = base.root / name, tree / name
            if not source.is_file():
                continue  # a deleted test stays: it is not among the new ones
            if inside(dest, tree) is None:
                continue  # a link that leads out of the snapshot
            with contextlib.suppress(OSError):
                undo[dest] = dest.read_bytes() if dest.is_file() else None
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(source.read_bytes())
                _forget_compiled(dest)

    # -- how other tests did -------------------------------------------------------------

    async def statuses(self, ids: list[str]) -> dict[str, str]:
        """ok | bad | skip | absent | unknown for each."""
        base, runner = self.base, self.runner
        if base is None or not ids:
            return {}
        key = f"final|{runner.cwd}|{runner.python}|{shlex.join(runner.extra)}"
        async with base._lock:
            todo = [i for i in ids if (key, i) not in base.results]
            place = await self.place() if todo else None
            if place is not None:
                for i, state in (await self._ask(todo, place, base)).items():
                    base.results[(key, i)] = state
        return {i: base.results.get((key, i), "unknown") for i in ids}

    async def _ask(self, ids: list[str], place: Place, base: Baseline) -> dict[str, str]:
        """What a run shows. Nothing for what the time limit left open: it may be asked again."""
        states: dict[str, str] = {}
        here = []
        for i in ids:
            file = i.partition("::")[0]
            if (place.tree / file).is_file():
                here.append(i)
            elif file not in base.untracked:  # those are not in the snapshot: no claim
                states[i] = "absent"
        if not here:
            return states
        asked = here
        if whole := len(here) > MAX_IDS:  # too many to name: their files
            asked = list(dict.fromkeys(i.partition("::")[0] for i in here))[:MAX_IDS]
            here = [i for i in here if i.partition("::")[0] in asked]
        run = await self.run(
            [self.runner.target(i) for i in asked], place, options=plain_options(self.runner.extra)
        )
        gone = not_found(run.text, place.tree)
        complete = run.code in (0, 1) and " deselected" not in run.text
        for i in here:
            state = run.state(i)
            if state == "unknown":
                state = gone.get(i, state)
            if state == "unknown" and whole and complete:
                file = i.partition("::")[0]
                loaded = gone.get(file) or run.state(file)
                state = "absent" if loaded in ("ok", "skip") else loaded
            if state != "unknown" or run.code is not None:
                states[i] = state
        return states


async def finish(work: Any) -> None:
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


async def _restore(laying: asyncio.Future[None], undo: Undo) -> None:
    await asyncio.gather(laying, return_exceptions=True)  # it still fills ``undo``
    await asyncio.to_thread(put_back, undo)


def put_back(undo: Undo) -> None:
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
