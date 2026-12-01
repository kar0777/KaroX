# Pre-registration: duel12g — KaroX vs OpenCode vs Claude Code on free GLM ($0)

Written 2026-12-01 before any run. Why: the user found the Haiku bar run (~$5-10) too expensive and asked for better,
cheaper tests ("Это дорого сделай более лучшие и дешевые тесты").

**Cheaper:** every arm runs on GLM-5.3-Flash on the dahl2 lane ($0). Claude Code reaches it through the
`claude-haiku-5-5` alias of that lane, which GLM serves (bench commits "gateway(dahl2)" and "profile(dahl2)").
The result is "which CLI is better on GLM", not on Haiku.

**Better:**
- Only fresh, audited tasks are used. The pool is the pool12 holdout of 62 tasks (`pool12_frozen.json`), audited blind by Codex gpt-6.2-sol and gpt-6.1-sol on 2026-12-01 (`fair_audit/pool12.json`). Labels: FAIR 36, PARTIAL 7, UNFAIR 18, DISPUTED 1. Only the 36 FAIR ids are run and scored:
  704 705 707 716 725 726 730 731 734 737 742 743 745 748 753 755 758 768 771 773 774 775 776 778 782 784 788 792 793 796 797 802 804 805 806 810.
- Attempts are adaptive:
  - Stage 1: one attempt per task and arm.
  - Stage 2: two more attempts per arm, only on tasks where the arms disagreed in stage 1 (not all solved and not all failed).
  - Tasks every arm solves, or none solves, cannot separate the CLIs, so they get no further attempts. They still count in the totals.
- All arms run side by side in one job per task: same runner, same load.

**Arms.**
- karox6: the bench-repo wheel dev78, with shipped defaults (no extra flags).
- opencode_v2: OpenCode 2.3.2.
- claude_code: Claude Code 2.1.329.

The job runs with `arms=karox6+opencode_v2+claude_code`, `upstream=dahl2`, `parallel=12`.

**Validity.** The trio_report.py rule applies: a task counts only if every arm's trials on it are valid. A void task is re-run once. Trajectories are read only for infra failures.

**Primary.**
- The measure is each arm's solve rate per task: solves divided by attempts.
- KaroX minus each rival is compared per task, as a mean over the valid FAIR tasks, with a 95% bootstrap CI over tasks (10,000 resamples, seed 12).
- KaroX "leads" a rival only if that CI is above 0. A CI containing 0 is a tie.

**Secondary (reported, not decisive):**
- agent wall time, as a geometric mean ratio per task;
- audit tokens, at one price list;
- CPU-seconds and peak memory (eval_cstats.py);
- verified-but-wrong finishes.

**Haiku follow-up (≤ $1):** only if GLM shows a lead or a loss whose CI excludes 0, and only on the discriminating tasks.
