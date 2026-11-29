# Pre-registration: V1 proportional-verification prompt — speed screen on dev tasks

Written 2026-11-29 before the run. Motivation (pool10-late + pool11 telemetry, bench/PROGRESS.md): KaroX makes
fewer model calls than Claude Code and OpenCode with the same model time, but is slower (geo wall 1.16x CC, 1.30x
OpenCode on pool11) because it runs whole test suites and waits on them (71 waits >= 300 s). A $0 counterfactual
shows the wait cap is not the lever (capping every wait at 120 s with zero replacement cost would still leave
1.09x vs OpenCode, and wait30/wait57 failed before); what remains is which tests the model chooses to run.

**Variant.** The V1 wording written on 2026-11-14 (PROGRESS.md, never run: the queue died on HTTP 402), unchanged,
so it is not lifted from these trajectories:
`--append-system-prompt "Keep verification proportional to the change: run the tests that cover the code you
changed and a short reproduction, and a wider test run at most once. Do not write extra test tooling or wait on long
background runs. Once the relevant tests pass, stop and report."`

**Tasks (dev, outcomes and trajectories already seen).** The 45 pool10-late/pool11 tasks where a KaroX trial
waited >= 120 s on one command (`karox6-bench-data/work/sets_p10l_p11.json`, "long"): where the lever can fire.

**Arms (one job per task, side by side).** karox6 = dev70, karox6b = dev70 + V1 flag. Haiku 5.5, anthropic lane,
2 attempts, parallel 10. Two batches (tasks in id order, first 23 / last 22), gate between them as eval_pool10l.

**Decision (screen, not adoption).** V1 goes to a fresh-pool confirmation iff all of:
geometric wall ratio V1/dev70 <= 0.85 with 95% CI upper < 1.0 (paired bootstrap over tasks, 10 000, seed 1);
solve difference lower CI bound > -8 pp; cost/solve ratio <= 1.05. Otherwise V1 is rejected and harness speed
tuning stays stopped (council rule of 2026-11-23).

**Budget.** ~180 KaroX trials at ~$0.012 + interview: expected ~$2.5, cap $4.
