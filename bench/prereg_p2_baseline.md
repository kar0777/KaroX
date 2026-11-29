# Pre-registration: P2 — baseline comparisons re-run only the failing tests (speed screen, dev tasks)

Written 2026-11-29 before the run (bench/audit26.md, lever P2). $0 counterfactual: 121 of 218 KaroX
trials ran a stash-and-rerun baseline (207 runs, 9847 s); re-running only the failing test ids would save
~39 s per trial (398 s -> ~359 s; Claude Code 375 s), with the same information (which failures predate the
change). Unlike V1 it does not reduce verification of the change itself.

**Variant.** dev70 + `--append-system-prompt "To check whether a test failure predates your change, re-run
only the failing tests on the original code (for example git stash, those test ids, git stash pop), not the
whole suite again."` Written from the counterfactual's mechanism, not from any one trajectory; no task,
repository or library named.

**Tasks.** The 53 pool10-late/pool11 tasks where a KaroX trial ran a baseline comparison
(`karox6-bench-data/work/p2_tasks.json`). Dev tasks: outcomes and trajectories already seen.

**Arms.** karox6 = dev70, karox6b = dev70 + flag. Haiku 5.5, anthropic lane, 2 attempts, parallel 10.
Batch B1 = first 27 ids, B2 = last 26; B2 runs only if B1 is not already failing on solves (B1 solve
difference > -15 pp).

**Decision (screen).** P2 goes to a fresh-pool confirmation iff all of: geometric wall ratio P2/dev70
<= 0.93 with 95% CI upper < 1.0 (paired bootstrap over tasks, 10 000, seed 1); solve difference lower CI
bound > -8 pp; cost/solve ratio <= 1.05. Otherwise rejected. Voids/infra as eval_pool10l.

**Budget.** ~212 trials at ~$0.012: ~$2.6, cap $4.
