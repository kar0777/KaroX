"""final_check: the whole last verification of a change in one call (pytest).

Bench trials reach a working fix as fast as other agents and then spend most of their time
on the final check: the new test, the same test on the original code (``git stash``, run,
``git stash pop``), the related tests, those that failed once more on the original code,
``git status`` - about six test runs, one after another. Here KaroX does the sequence
itself. The original code is the session's snapshot (baseline.py), so the work tree is never
touched, and independent runs go side by side when they are small and the machine has room."""

from __future__ import annotations

from karox6.tools.finalcheck.changed import has_pytest
from karox6.tools.finalcheck.tool import FinalCheckTool

__all__ = ["FinalCheckTool", "has_pytest"]
