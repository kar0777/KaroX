# Pre-registration: tw76g — dev76 failure-cause block vs dev75 test watch, free GLM (Dahl)

Written 2026-11-30 before the run.

**Why.** tw75g: with the dev75 watch the model ran more tests (10.9 -> 13.3 runs per trial) and reran the same
tests after a `| tail` hid the error (113 -> 157 same-test reruns). dev76 replaces the notes with one block:
totals, each distinct failure cause (message + where) unless the visible output shows it, the baseline status
per test, and a "did not finish" line for a pytest killed before its summary.

**Tasks.** 24 p2 dev tasks (night_tasks lines) where both arms of tw74g/tw75g ran >= 5 filtered pytest commands:
658,681,698,633,598,592,632,591,673,597,687,665,656,675,684,688,530,644,574,584,649,690,659,575.
They are dev tasks already seen (the change is generic: no task-specific rule).

**Arms.** karox6 = dev75 `--baseline-check --test-watch`; karox6b = dev76 `--baseline-check --test-watch`.
dahl2, 1 attempt, parallel 12, $0.

**Primary (all three).**
1. Same-target reruns without an edit (a pytest command whose test targets equal the previous pytest
   command's, no file-writing tool call in between): dev76 <= 0.75 x dev75.
2. Test-run seconds dev76 <= dev75 (no slowdown).
3. Solves dev76 >= dev75 - 1.

**Hand-checked, must be 0:** a block that states something false (wrong cause, wrong "before" status,
"did not finish" for a pytest that finished or was still running).

**Reported:** pytest runs per trial, blocks shown, "error shown above" share, geo wall, tokens, CPU / peak memory.
Passing earns a <= $1 Haiku check; failing means back to analysis, not a retry on the same tasks.
