"""What final_check tells the model: its lines, the output behind them and the verdict."""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field

from karox6.context.spill import limit_output
from karox6.tools.base import ToolContext, ToolResult
from karox6.tools.baseline import git
from karox6.tools.files import is_generated
from karox6.tools.finalcheck.outcome import Outcome

TAIL_CHARS = 6000
SHOWN = 10
# models ran the whole suite again after a bare "passed"
VERIFIED = (
    "The change is verified. Leave the whole suite to CI: run no more tests unless you edit "
    "the code again or the user asked for them."
)
GOES_ON = (
    "The remaining tests go on beside the chat; if one fails, KaroX gives you the result and you "
    "repair it then. Do not wait for them and run no tests: answer the user now and mention that "
    "the remaining tests are still running."
)


def names(ids: Sequence[str]) -> str:
    more = f" (+{len(ids) - SHOWN} more)" if len(ids) > SHOWN else ""
    return ", ".join(ids[:SHOWN]) + more


@dataclass(slots=True)
class Report:
    lines: list[str] = field(default_factory=list)
    tails: list[tuple[str, str]] = field(default_factory=list)  # (of what, its output)
    failed: bool = False
    cut: bool = False  # the time limit left tests out
    shown: bool = False  # a new test fails or cannot run on the original code
    related: bool = False  # other tests passed as well
    unknown: bool = False  # failures whose result on the original code is not known

    def say(self, line: str) -> None:
        self.lines.append(line)

    def named(self, label: str, ids: Sequence[str]) -> None:
        if ids:
            self.say(f"{label}: {names(ids)}")

    def no_result(self, label: str, run: Outcome) -> None:
        self.failed = True
        how = (
            "stopped at the time limit"
            if run.code is None
            else f"pytest ended with exit code {run.code}"
        )
        self.say(f"{label}: {how} ({run.seconds:.1f} s).")
        self.tails.append((label.lower(), run.text))

    def bad_end(self, run: Outcome) -> None:
        """pytest itself failed (a coverage limit, a hook, a crash), whatever the tests did."""
        if run.cases and run.code not in (None, 0, 5) and (run.code != 1 or not run.bad):
            self.failed = True
            self.say(f"pytest ended with exit code {run.code}, not because of a failing test.")
            self.tails.append(("pytest run", run.text))

    def changed_files(self, ctx: ToolContext) -> None:
        done = git(ctx.workspace, "status", "--short")
        if done is None or done.returncode != 0:
            return
        rows = done.stdout.decode("utf-8", "replace").rstrip().splitlines()
        # What the test run itself left there; models spent a step on deleting it.
        rows = [row for row in rows if not (row.startswith("?? ") and is_generated(row[3:]))]
        more = f"\n(+{len(rows) - 40} more)" if len(rows) > 40 else ""
        self.say("Changed files (git status --short):\n" + "\n".join(rows[:40]) + more)

    def _verdict(self) -> str:
        if self.failed:
            return "FAILED"
        if self.unknown:
            return "incomplete: see the failures with an unknown original result"
        return "passed as far as it ran" if self.cut else "passed"

    def result(self, ctx: ToolContext, started: float) -> ToolResult:
        text = "\n".join(self.lines)
        for label, tail in self.tails:
            shown, _ = limit_output(
                tail.strip(),
                spill_dir=ctx.spill_dir,
                name="final_check",
                max_chars=TAIL_CHARS,
                head_ratio=0.2,
            )
            text += f"\n\nOutput of the {label}:\n{shown}"
        took = time.monotonic() - started
        good = not self.failed and not self.unknown
        verified = good and not self.cut and self.shown and self.related
        text += f"\n[final_check: {self._verdict()}, {took:.1f} s"
        text += f". {VERIFIED}]" if verified else "]"
        meta = {"final_check": good, "verdict": self._verdict(), "seconds": round(took, 1)}
        return ToolResult(text, meta=meta)
