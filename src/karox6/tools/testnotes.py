"""What KaroX adds after a finished test command: from the test watch, one block per pytest run
(totals, each distinct failure cause, how the failing tests did before this session's changes)
and the path of a file holding every failure in full; a line when pytest was killed before its
summary; without the watch, the baseline check's own note."""

from __future__ import annotations

import contextlib
import itertools
import time
from pathlib import Path
from typing import TYPE_CHECKING

MAX_BLOCKS = 3  # pytest runs reported in one answer (the last ones)
MAX_DETAILS_BYTES = 3_000_000
MAX_LISTED = 2000

from karox6.tools.testwatch import (  # noqa: E402
    BLOCK_CAP,
    RunReport,
    read_reports,
    repo_id,
    report_block,
    unfinished_block,
)

if TYPE_CHECKING:
    from karox6.tools.base import ToolContext
    from karox6.tools.proc import ProcessRun


async def finished_notes(
    ctx: ToolContext,
    run: ProcessRun,
    command: str,
    output: str,
    cwd: Path | None,
    *,
    visible: str | None = None,
) -> tuple[str, bool]:
    """(text to append, whether the baseline check contributed). ``output`` is the whole
    output; ``visible`` the part the model sees in this answer (an error shown there is not
    repeated), the whole output when None."""
    notes = ""
    if ctx.test_clock is not None and not run.clocked and not run.active:
        run.clocked = True
        if not run.killed:  # a killed run's time says nothing about the suite
            notes += ctx.test_clock.finished_note(command, run.run_s, cwd)
    if run.tests_noted:  # the shell answer and a later job_output: one note
        return notes, False
    reports: list[RunReport] = []
    watch = run.watch if ctx.test_watch is not None else None
    if ctx.test_watch is not None and watch is not None:
        if failed := ctx.test_watch.load_failed(output):
            notes += "\n" + failed
        reports = read_reports(watch)
    seen = output if visible is None else visible
    if watch is not None and reports and (reports[-1].totals is not None or not run.active):
        used = False
        many = len(reports) > 1
        cap = BLOCK_CAP if not many else max(400, BLOCK_CAP // min(len(reports), MAX_BLOCKS))
        if len(reports) > MAX_BLOCKS:
            notes += f"\n[KaroX: {len(reports)} pytest runs; the last {MAX_BLOCKS} follow]"
        for index, report in enumerate(reports, 1):
            if index <= len(reports) - MAX_BLOCKS:
                continue
            if report.totals is None:
                if index == len(reports):
                    notes += unfinished_block(watch, report)
                else:
                    notes += f"\n[KaroX pytest run {index} of {len(reports)}: did not finish]"
                continue
            statuses: dict[str, str] = {}
            if not many and ctx.baseline is not None:  # one pytest: its options are known
                statuses = await _statuses(ctx, report, command, cwd)
            used = used or bool(statuses)
            notes += report_block(report, seen, statuses, index=index if many else None, cap=cap)
        notes += _failures_file(ctx, watch, reports)
        _forget(watch)
        run.tests_noted = True
        return notes, used
    if ctx.baseline is not None and not reports:
        note = await ctx.baseline.annotate(
            command, output, ctx.env, ctx.deadline, cwd, junit=run.junit
        )
        if note:
            run.tests_noted = not run.active
            return notes + "\n" + note, True
    return notes, False


async def _statuses(
    ctx: ToolContext, report: RunReport, command: str, cwd: Path | None
) -> dict[str, str]:
    """Cause id -> how it did before this session's changes. The re-run budget covers one
    test of each distinct error first: 30 tests sharing one error would use it all."""
    assert ctx.baseline is not None
    groups: dict[tuple[str, str], list[str]] = {}
    ids: dict[str, str] = {}
    for c in report.causes:
        if c.when != "collect" and (rid := repo_id(report, c, ctx.baseline.root)):
            ids[c.id] = rid
            groups.setdefault((c.when, c.msg), []).append(rid)
    ordered = [i for i in itertools.chain(*itertools.zip_longest(*groups.values())) if i]
    known = list(dict.fromkeys(ordered))
    if not known:
        return {}
    got = await ctx.baseline.statuses(command, known, ctx.env, ctx.deadline, cwd)
    if not got:
        return {}
    statuses = {cid: got.get(rid, "unknown") for cid, rid in ids.items()}
    # a test that passed before and failed in a bigger run: does it pass on its own now?
    t = report.totals or {}
    ran = t.get("passed", 0) + t.get("failed", 0) + t.get("skipped", 0)
    passed_before = [rid for cid, rid in ids.items() if statuses.get(cid) == "pass"]
    if passed_before and ran > len(ids):
        now = await ctx.baseline.alone_now(
            command, list(dict.fromkeys(passed_before)), ctx.env, ctx.deadline, cwd
        )
        for cid, rid in ids.items():
            if statuses.get(cid) == "pass" and now and now.get(rid) == "pass":
                statuses[cid] = "alone"
    return statuses


def _failures_file(ctx: ToolContext, watch: Path, reports: list[RunReport]) -> str:
    """Every failing test and its full traceback and captured output, in a file the model
    reads instead of running the tests again to see what a filter (`| tail`) or the block's
    cap hid."""
    details = watch.with_name(watch.name + ".details")
    failing = list(dict.fromkeys(i for r in reports for i in r.failed_ids))
    target = ctx.spill_dir / f"pytest-failures-{time.monotonic_ns()}.txt"
    try:
        if not failing or not details.is_file():
            return ""
        ctx.spill_dir.mkdir(parents=True, exist_ok=True)
        listing = "\n".join(failing[:MAX_LISTED])
        if len(failing) > MAX_LISTED:
            listing += f"\n(+{len(failing) - MAX_LISTED} more)"
        with details.open("rb") as fh:
            body = fh.read(MAX_DETAILS_BYTES).decode("utf-8", "replace")
        part = target.with_suffix(".part")
        part.write_text(f"Failing tests ({len(failing)}):\n{listing}\n\n{body}", "utf-8")
        part.replace(target)
    except OSError:
        return ""
    finally:
        _forget(details)
    return (
        f"\n[KaroX: {target} lists the {len(failing)} failing test ids, one per line, then "
        "the traceback and captured output pytest reported for each]"
    )


def _forget(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
