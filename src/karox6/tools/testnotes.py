"""What KaroX adds after a finished test command: one block from the test watch (totals, each
distinct failure cause, how the failing tests did before this session's changes), a line when
pytest was killed before its summary, or, without the watch, the baseline check's own note."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import TYPE_CHECKING

from karox6.tools.testwatch import read_report, repo_id, report_block, unfinished_block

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
    if run.tests_noted:  # the shell answer and a later job_output: one note
        return "", False
    notes = ""
    report = None
    watch = run.watch if ctx.test_watch is not None else None
    if ctx.test_watch is not None and watch is not None:
        if failed := ctx.test_watch.load_failed(output):
            notes += "\n" + failed
        report = read_report(watch)
    if watch is not None and report is not None and report.totals is not None:
        statuses: dict[str, str] = {}
        if ctx.baseline is not None:
            ids = {
                c.id: rid
                for c in report.causes
                if c.when != "collect" and (rid := repo_id(report, c, ctx.baseline.root))
            }
            known = list(dict.fromkeys(ids.values()))
            got = (
                await ctx.baseline.statuses(command, known, ctx.env, ctx.deadline, cwd)
                if known
                else None
            )
            if got:
                statuses = {cid: got.get(rid, "unknown") for cid, rid in ids.items()}
            # a test that passed alone before and failed in a bigger run: alone now too?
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
        block = report_block(report, output if visible is None else visible, statuses)
        _forget(watch)  # the session wrote its totals: nothing more will come
        run.tests_noted = True
        return notes + block, bool(statuses)
    if watch is not None and not run.active:
        block = unfinished_block(watch, report)
        _forget(watch)
        if block:
            run.tests_noted = True
            return notes + block, False
    if ctx.baseline is not None and report is None:
        note = await ctx.baseline.annotate(
            command, output, ctx.env, ctx.deadline, cwd, junit=run.junit
        )
        if note:
            run.tests_noted = not run.active
            return notes + "\n" + note, True
    return notes, False


def _forget(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
