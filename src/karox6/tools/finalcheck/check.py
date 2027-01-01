"""One final check: which tests run where and in what order, and what that says."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field

from karox6.tools.base import ToolResult
from karox6.tools.baseline import Baseline
from karox6.tools.finalcheck.changed import changed_tests
from karox6.tools.finalcheck.original import OriginalCode, finish
from karox6.tools.finalcheck.outcome import Outcome
from karox6.tools.finalcheck.report import GOES_ON, Report, names
from karox6.tools.finalcheck.runner import How, Runner, room
from karox6.tools.finalcheck.targets import merged, not_found, plain_options
from karox6.tools.proc import ProcessRun

AFTER_S = 60  # for the comparisons with the original code once the time is up
_CANNOT_LOAD = re.compile(r"^E\s+(\w*(?:Error|Exception)\b.*)$", re.M)
_PASSED_THERE = ("ok", "skip", "absent")  # not known to fail on the original code


@dataclass(slots=True)
class Check:
    runner: Runner
    report: Report = field(default_factory=Report)
    original: OriginalCode = field(init=False)
    base: Baseline | None = field(init=False)
    absent: set[str] = field(default_factory=set)  # targets that name no test
    gone: bool = False  # the new tests, or all of the related ones, do not exist
    compared: bool = False  # the run of all tests is over, some of them may be repeated
    changed: set[str] = field(default_factory=set)  # new tests the change added or edited
    new: list[str] = field(default_factory=list)
    before: Outcome | None = None  # the new tests on the original code
    started: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self.original = OriginalCode(self.runner)
        # What the change is compared with, even if the snapshot cannot be unpacked later on.
        self.base = self.original.base

    async def run(self, new: list[str], related: list[str]) -> ToolResult:
        ctx = self.runner.ctx
        if ctx.broad_runs is not None:
            await asyncio.to_thread(ctx.broad_runs.seen, ctx)
        new = self._existing(new, "new_tests")
        related = self._existing(related, "related_tests")
        self.new = new
        if new or related:
            await self._verify(new, related)
        return self.report.result(ctx, self.started)

    async def so_far(self) -> ToolResult | None:
        """Before the end: what there is to tell when all of it is good, else None. Without a
        snapshot nobody could tell later whether the code is still the same."""
        run = await asyncio.to_thread(self.runner.so_far)
        mine = self._cases_of(run, self.new)
        others = [i for i in run.cases if i not in mine]
        over = self.base is None or self.compared or self.report.failed or run.bad
        if over or not others or next(reversed(run.cases)) in mine:
            return None
        if any(not self._cases_of(run, [t]) for t in self.new):
            return None
        early, self.report = self.report, Report(lines=list(self.report.lines))
        if mine:
            self._new_now({i: run.cases[i] for i in mine}, "", self.before, False)
        early, self.report = self.report, early
        if mine and not early.shown:
            return None
        early.say(f"Related tests so far: {run.of(others)}. {GOES_ON}")
        await asyncio.to_thread(early.changed_files, self.runner.ctx)
        took = time.monotonic() - self.started
        return ToolResult("\n".join(early.lines) + f"\n[final_check: passed so far, {took:.1f} s]")

    def _existing(self, targets: list[str], what: str) -> list[str]:
        """pytest runs nothing at all when one path is wrong: leave such paths out, say so."""
        gone = [t for t in targets if not (self.runner.cwd / t.split("::", 1)[0]).exists()]
        if gone:
            self.report.say(f"No such file, left out of {what}: {', '.join(gone)}")
            if what == "new_tests" or len(gone) == len(targets):
                self.gone = self.report.failed = True
        return [t for t in targets if t not in gone]

    async def _verify(self, new: list[str], related: list[str]) -> None:
        before, rest = await self._first_runs(new, related)
        self.compared = True
        lost = self._missing_results(new, related, rest)
        extra = None
        if lost and (related or rest.cases) and rest.code in (None, 0, 1, 5):
            extra = await self._left_out(lost, len(new))
        now = {i: rest.cases[i] for i in self._cases_of(rest, new)}
        if extra is not None:
            now |= extra.cases
            self.report.bad_end(extra)
            self.report.cut = extra.code is None
        await self._older_apart(now, new, rest)
        if now:
            cut = (rest if extra is None else extra).code is None
            self._new_now(now, (extra if extra and extra.bad else rest).text, before, cut)
        if extra and extra.cases and rest.code == 5 and not rest.cases:
            self.report.say("Related tests: pytest collected none.")
        else:
            await self._related(rest, set(now))
        await asyncio.to_thread(self.report.changed_files, self.runner.ctx)

    def _missing_results(self, new: list[str], related: list[str], rest: Outcome) -> list[str]:
        """Mark absent targets as failures and return new tests still worth running."""
        absent = [t for t in (*new, *related) if self.runner.node(t) in self.absent]
        if any(t in absent for t in new) or (related and all(t in absent for t in related)):
            self.gone = self.report.failed = True
        return [t for t in new if t not in absent and not self._cases_of(rest, [t])]

    # -- the runs ------------------------------------------------------------------------

    async def _first_runs(
        self, new: list[str], related: list[str]
    ) -> tuple[Outcome | None, Outcome]:
        """The new tests on the original code, and all tests on the change in one process."""
        base = self.base
        targets = merged(new, related, self.runner.cwd)
        before: Outcome | None = None
        if base is None:
            rest = await self._on_change(targets)
        else:
            if new:
                base.extract()  # while the first run goes
            async with base._lock:  # the snapshot holds the new tests meanwhile
                before, rest = await self._both(new, targets)
        if rest.code is None:  # the comparisons are small: a little time for them
            until = min(self.runner.latest, time.monotonic() + AFTER_S)
            self.runner.deadline = max(self.runner.deadline, until)
            never = before is None or (before.code is None and not before.seconds)
            if new and never and base is not None:  # not one that used up its time
                async with base._lock:
                    before = await self.original.with_tests(new)
        return before, rest

    async def _both(self, new: list[str], targets: list[str]) -> tuple[Outcome | None, Outcome]:
        if not new:
            return None, await self._on_change(targets)
        if not room():
            rest = await self._on_change(targets)
            # out of time: ``_first_runs`` asks later, with a little time added
            return (None if rest.code is None else await self.original.with_tests(new)), rest
        together: list[ProcessRun] = []
        first = asyncio.ensure_future(self.original.with_tests(new, together))
        first.add_done_callback(self._keep_before)
        second = asyncio.ensure_future(self._on_change(targets, together))
        try:
            before, rest = await asyncio.gather(first, second)
        except BaseException:
            for task in (first, second):
                task.cancel()
            await finish(asyncio.gather(first, second, return_exceptions=True))
            raise
        if before is not None and before.stopped:
            before = await self.original.with_tests(new)
        return before, rest

    def _keep_before(self, run: asyncio.Future[Outcome | None]) -> None:
        if not run.cancelled() and run.exception() is None:
            self.before = run.result()

    async def _on_change(
        self, targets: Sequence[str], together: list[ProcessRun] | None = None
    ) -> Outcome:
        """A run in the work tree. A test that does not exist is named in the report, one
        whose file does not import has failed."""
        root = self.runner.root
        out = await self.runner.tolerant(targets, self.runner.cwd, root, How(together=together))
        gone = not_found(out.text, root)
        for i, state in gone.items():  # unless pytest reported the file already
            if state == "bad" and i.split("::", 1)[0] not in out.cases:
                out.cases[i] = "bad"
        if out.code == 4 and out.bad:
            out.code = 1
        absent = [i for i, state in gone.items() if state == "absent"]
        if absent:
            self.report.named("No such test, left out", absent)
            self.absent.update(absent)
            self.report.failed = self.report.failed or not out.cases
        return out

    async def _again(self, ids: list[str]) -> Outcome:
        """These tests alone, on the change."""
        targets = [self.runner.target(i) for i in ids]
        options = plain_options(self.runner.extra)
        return await self.runner.pytest(targets, self.runner.cwd, How(options=options))

    async def _left_out(self, lost: list[str], new: int) -> Outcome:
        """New tests the common run had no result for, run by name: pytest leaves some
        files out of a wider target (python_files, norecursedirs)."""
        extra = await self._on_change(lost)
        still = [t for t in lost if not self._cases_of(extra, [t])]
        meant = any("::" in t for t in still) or " deselected" in extra.text
        if extra.code in (0, 1, 5) and len(still) < new and not meant:
            if still:  # a changed base class or helper
                self.report.say(f"No tests in: {', '.join(still)}")
        elif not extra.cases:
            self.report.no_result("New tests", extra)
        elif still and extra.code is not None:
            self.report.failed = True
            self.report.say(f"New tests that did not run: {', '.join(still)}")
        return extra

    def _cases_of(self, run: Outcome, targets: list[str]) -> list[str]:
        """The cases of ``run`` that belong to ``targets``."""
        wanted = [w for t in targets if (w := self.runner.node(t))]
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

    # -- the new tests -------------------------------------------------------------------

    async def _older_apart(self, now: dict[str, str], new: list[str], rest: Outcome) -> None:
        """Failing older tests in a file given as a whole are judged as related ones."""
        base = self.base
        if base is None:
            return
        named = self._cases_of(Outcome(cases=now), [t for t in new if "::" in t])
        asked = [i for i in now if now[i] != "skip" and "::" in i]
        self.changed = await asyncio.to_thread(changed_tests, base, asked)
        for i in asked:
            if now[i] == "bad" and i not in named and i not in self.changed:
                rest.cases[i] = now.pop(i)

    def _new_now(self, now: dict[str, str], text: str, before: Outcome | None, cut: bool) -> None:
        until = ", stopped at the time limit: some may not have run" if cut else ""
        self.report.say(f"New tests on your change: {Outcome(cases=now).of(list(now))}{until}.")
        if "bad" in now.values():
            self.report.failed = True
            self.report.tails.append(("tests on your change", text))
        passed = [i for i, state in now.items() if state == "ok"]
        label = "New tests on the original code"
        if not passed:
            return
        if before is None:
            self.report.say(f"{label}: not run (no snapshot of the original code).")
        elif before.code is None:
            self.report.say(f"{label}: no result within the time limit.")
        else:
            self._new_before(label, passed, before)

    def _new_before(self, label: str, passed: list[str], before: Outcome) -> None:
        there: dict[str, list[str]] = {"bad": [], "missing": [], "skip": [], "ok": []}
        for i in passed:
            there[before.cases.get(i, "missing")].append(i)
        caught, missing, skipped, same = there.values()
        took = f"({before.seconds:.1f} s)"
        why = _CANNOT_LOAD.findall(before.text)
        # a file that does not load, or a conftest.py: not a pytest that never started
        unloaded = bool(missing and why and (before.not_loaded or not before.cases))
        self.report.shown = bool(caught) or unloaded
        if caught:
            told = f"{len(caught)} fail there, so they show the change {took}"
            self.report.say(f"{label}: {told}: {names(caught)}")
        if missing:
            what = "they" if len(missing) == len(passed) else f"{len(missing)}"
            if unloaded:
                told = f"cannot be loaded or run there ({why[-1][:200]})"
            else:
                told = "gave no result there"
                if not before.cases:
                    told += f", pytest ended with exit code {before.code}"
            self.report.say(f"{label}: {what} {told} {took}.")
        self.report.named(f"{label}: skipped there", skipped)
        if same and len(same) == len(passed):
            told = "all pass there too, so none of them shows the change"
            self.report.say(f"{label}: {told} {took}.")
        else:
            added = [i for i in same if i in self.changed]
            self.report.named("  added or changed, but pass there too", added)

    # -- the related tests ---------------------------------------------------------------

    async def _related(self, rest: Outcome, new: set[str]) -> None:
        """``new``: the cases of the new tests in the same run, reported already."""
        report = self.report
        if not rest.cases and rest.code != 0:
            report.no_result("Tests on your change", rest)
            return
        report.related = any(v == "ok" and i not in new for i, v in rest.cases.items())
        label = "All tests on your change" if new else "Related tests on your change"
        until = ""
        if rest.code is None:
            until = ", stopped at the time limit: the tests after that did not run"
            report.cut = True
        report.say(f"{label}: {rest.count()} ({rest.seconds:.1f} s{until}).")
        if rest.running:
            await self._unended(rest.running)
        report.bad_end(rest)
        ids = [i for i in rest.bad if i not in new]
        if ids and await self._failures(ids) and not report.tails:
            report.tails.append(("tests on your change", rest.text))

    async def _failures(self, ids: list[str]) -> bool:
        """Tests that fail on the change: old failures, unsteady ones, or broken by it?
        True: some may be broken by it."""
        report = self.report
        old = await self.original.statuses([i for i in ids if ".py" in i])
        broken = [i for i in ids if old.get(i) in _PASSED_THERE]
        if broken:  # two runs may have disturbed each other, ask again alone
            inner, broken = await self._confirmed(broken, old)
            ids = ids + inner
        known = [i for i in ids if old.get(i) == "bad"]
        # the "1 error" of the counts: without its name models ran the tests again to find it
        report.named(
            "  cannot be loaded, neither on the original code", [i for i in known if "::" not in i]
        )
        report.named("  also failed on the original code", [i for i in known if "::" in i])
        report.named(
            "  passed on a copy of the original code, so your change probably broke them",
            [i for i in broken if old[i] == "ok"],
        )
        report.named(
            "  not run on the original code (new, skipped or expected to fail there), fail now",
            [i for i in broken if old[i] != "ok"],
        )
        unknown = [i for i in ids if old.get(i, "unknown") == "unknown"]
        report.named("  failing, original result unknown", unknown)
        report.failed = report.failed or bool(broken)
        report.unknown = report.unknown or bool(unknown)
        return bool(broken) or report.unknown

    async def _confirmed(
        self, suspects: list[str], old: dict[str, str]
    ) -> tuple[list[str], list[str]]:
        """Run the ``suspects`` again on their own. Returns tests found inside files that
        load now (their original results join ``old``), and what still fails."""
        again = await self._again(suspects)
        files = [i for i in suspects if "::" not in i and again.state(i) == "ok"]
        inner = [i for i in again.bad if "::" in i and i.partition("::")[0] in files]
        if inner:  # the file loads on its own, but tests in it fail
            more = await self.original.statuses(inner)
            old |= {i: more.get(i, "unknown") for i in inner}
            suspects = suspects + [i for i in inner if old[i] in _PASSED_THERE]
        late, calm, quiet, broken = [], [], [], []
        for i in suspects:
            state = again.state(i)
            # of a file some tests may not have run
            open_ = ("unknown",) if "::" in i else ("unknown", "ok", "skip")
            if again.code is None and state in open_:
                late.append(i)
            elif state == "ok":
                calm.append(i)
            elif state == "skip" == old.get(i):
                quiet.append(i)
            else:
                broken.append(i)
        report = self.report
        report.named("  passed when run again on their own (order or timing)", calm)
        report.named(
            "  fail only together with other tests (skipped alone, as on the original code), "
            "original result unknown",
            quiet,
        )
        report.named(
            "  passed on a copy of the original code, no time to run them again on your change "
            "(flaky, or your change broke them)",
            [i for i in late if old[i] == "ok"],
        )
        report.named(
            "  fail, new or skipped on the original code, no time to run again",
            [i for i in late if old[i] != "ok"],
        )
        report.unknown = bool(quiet or late)
        return inner, broken

    async def _unended(self, ids: list[str]) -> None:
        """Tests that were running at the time limit: slow ones, or ones the change hangs?"""
        self.report.named("  running when it was stopped", ids)
        started = time.monotonic()
        old = await self.original.statuses(ids)
        took = time.monotonic() - started
        fine = [i for i in ids if old.get(i) == "ok"]
        if not fine:
            return
        until = self.runner.deadline
        self.runner.deadline = min(until, time.monotonic() + max(10.0, 3 * took))
        again = await self._again(fine)
        self.runner.deadline = until
        hang = again.code is None and again.seconds > 2 * took
        stuck = [i for i in fine if i in again.bad or (hang and i in again.running)]
        self.report.named(
            f"  pass on a copy of the original code (in {took:.0f} s at most), but on your "
            f"change fail or do not end (alone, {again.seconds:.0f} s)",
            stuck,
        )
        self.report.failed = self.report.failed or bool(stuck)
