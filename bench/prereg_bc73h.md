# Pre-registration: bc73h — dev73 `--baseline-check` on Haiku 5.5 (<= $1)

Written 2026-11-29 before the run. Follows bc72g (GLM, run 46289004122, 21 paired tasks): stash-baseline
time 0.10x, test time 0.61x, geo wall 0.73x, solves 13 -> 14, 61 notes (60 after filtered pytest output),
0 errors from the injected --junitxml. dev73 adds unittest support.

**Tasks.** The same 27 dev tasks as bc72g (`p2_tasks.json[0:27]`); Haiku saw them only in P2 B1 (dev70).
**Arms.** karox6 = dev73 (feature off), karox6b = dev73 + `--baseline-check`. anthropic lane, 1 attempt,
parallel 10. Budget ~$0.6, cap $1.
**Endpoints (as bc71).** GO iff stash-baseline seconds ratio <= 0.5 AND solves feature >= control - 1 AND
test-run seconds ratio <= 1.0. Reported, not gated: geo wall, cost, notes, junit errors, and (new, from
scripts/cstats.sh) per-trial container CPU-seconds and peak memory per arm: the feature must not cost
more than 1.10x CPU-seconds of the control on the paired tasks.
A GO here is still not the bar: the bar needs the fresh audited pool vs CC and OC.
