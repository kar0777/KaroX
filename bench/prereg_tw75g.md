# Pre-registration: tw75g — dev75 `--test-watch` screen on free GLM (Dahl), new tasks

Written 2026-11-30 before the run, after tw74g (whose primary metric counted productive waits and failed;
the endpoint below is chosen after seeing tw74g, on NEW tasks).

**Tasks.** 26 dev tasks `p2_tasks.json[27:53]` (634 ... 698), not used in tw74g.
**Arms.** karox6 = dev75 `--baseline-check`; karox6b = dev75 `--baseline-check --test-watch`. dahl2, 1 attempt,
parallel 12, $0.
**Primary.** Test-run seconds ratio feature/control <= 0.85 AND solves feature >= control - 1 AND 0 plugin load
failures. Reported: early returns (each hand-checked: was the named test really hung?), false alarms (test
finished within 30 s after the early return), geo wall, tokens, CPU / peak memory (cstats).
Passing only earns a <= $1 Haiku check.
