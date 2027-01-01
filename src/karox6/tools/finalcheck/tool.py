"""The ``final_check`` tool: its description for the model and its arguments."""

from __future__ import annotations

import time
from functools import partial
from typing import Any

from karox6.tools.base import ToolContext, ToolResult
from karox6.tools.finalcheck.check import AFTER_S, Check
from karox6.tools.finalcheck.runner import Runner
from karox6.tools.finalcheck.targets import all_results, from_here, interpreter, targets_of

TIMEOUT_S = 180  # recorded checks above it were whole suites, often run twice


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
        new = targets_of(args.get("new_tests"))
        related = targets_of(args.get("related_tests"))
        if not new and not related:
            return ToolResult("Error: give new_tests, related_tests or both.", is_error=True)
        cwd = ctx.resolve(str(args.get("workdir") or "."))
        if not cwd.is_dir():
            return ToolResult(f"Error: no such directory: {cwd}", is_error=True)
        python = interpreter(str(args.get("python") or "python").strip(), ctx, cwd)
        if python is None:
            return ToolResult(
                "Error: python must name an interpreter, e.g. `python`, `.venv/bin/python` or "
                "`uv run python`; run anything else with the shell tool.",
                is_error=True,
            )
        budget = float(max(10, int(args.get("timeout") or TIMEOUT_S)))
        left = ctx.wait_cap_s(budget + AFTER_S)
        now = time.monotonic()
        runner = Runner(
            ctx,
            python,
            all_results(targets_of(args.get("pytest_args"))),
            cwd,
            deadline=now + min(budget, left),
            latest=now + left,
        )
        check = Check(runner)
        run = check.run if ctx.later is None else partial(ctx.later.run, check)
        return await run(
            [from_here(t, cwd, ctx) for t in new], [from_here(t, cwd, ctx) for t in related]
        )
