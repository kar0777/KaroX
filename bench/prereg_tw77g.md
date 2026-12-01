# Pre-registration: tw77g — dev77 test watch on/off, pool12, free GLM (Dahl)

Written 2026-12-01 before the run. User chose to spend 24 pool12 tasks on this screen (they are no longer
blind for a later bar run).

**Tasks.** 24 of pool12 (night_tasks lines 701-810), seeded sample `random.Random(7677).sample(range(701, 811), 24)`:
706,708,709,713,714,715,718,720,735,740,746,751,756,766,767,770,772,777,780,783,786,803,808,809.
Not fairness-audited: paired arms share any unfair task.

**Arms.** Same wheel dev77. karox6 = `--baseline-check`; karox6b = `--baseline-check --test-watch`.
dahl2, 1 attempt, parallel 12, $0.

**Primary (all three).**
1. Test-run seconds watch <= 0.90 x no watch.
2. Solves watch >= no watch - 1.
3. Same-target pytest reruns without an edit between: watch <= no watch.

**Hand-checked, must be 0:** a false block statement (cause, "before" status, "passes alone", "did not finish").

**Reported:** pytest runs per trial, blocks, early returns (and repeats), geo wall, tokens, CPU / peak memory.
Passing earns a <= $1 Haiku check on other tasks. Failing: the watch stays an opt-in flag, back to analysis.
