# Pre-registration: pool11 trio — KaroX dev70 vs Claude Code vs OpenCode, same runner load

Written 2026-11-28 before any agent run on pool11 (tasks collected, validated and fairness-audited the same day,
bench/PROGRESS.md). Follows pool10-late: dev70 shipped (C), dev70 vs CC +12.5 pp [0.0, +26.8] at 0.57x
cost/solve, KaroX slower (geo wall ~1.35x). Trajectories never read except for infra failures.

**Pool.** pool11 = night ids 608-700 (`pool11_frozen.json`, bench commit fa674b9). Run: the 39 FAIR and 14 PARTIAL
ids (labels in `fair_pools.json`, fixed before this file). UNFAIR/DISPUTED are not run (they measure guessing).

**Arms (one job per task, side by side: 6 concurrent trials per runner for every arm).** karox6 = 6.0.0.dev70,
claude_code (2.1.329), opencode_v2 (OpenCode V2 2.3.2). Haiku 5.5, anthropic lane, 2 attempts, parallel 10,
one run at a time.

**Batches** (seeded shuffle, seed 20261129, of FAIR+PARTIAL), run one after another, each checked by the infra
gate of eval_pool11.py before the next (never on outcomes):
- B1: 610 617 618 620 630 632 633 637 646 650 665 684 692 694
- B2: 608 616 627 649 653 654 656 657 658 682 688 691 698
- B3: 623 634 644 648 659 664 666 675 676 681 690 693 695
- B4: 615 629 639 641 645 660 667 673 674 677 685 686 687
Gate: every trial reached the model, 2 rewards per task x arm, versions as above, no usage-limit failure, running
spend <= cap. A task whose runner dies (no artifact) is dropped for all arms, not re-run.

**Decisions (FAIR tasks, all batches pooled; per-task mean over attempts, paired bootstrap over tasks, 10 000
resamples, seed 1).**
- **L1 (KaroX leads CC on solves):** lower 95% CI bound of (dev70 - CC) > 0.
- **L2 (KaroX leads OpenCode on solves):** lower CI bound of (dev70 - OC) > 0.
- **K1 / K2 (cheaper than CC / OC):** upper CI bound of the cost/solve ratio < 0.85.
- **S1 / S2 (faster than CC / OC):** upper CI bound of the geometric wall ratio dev70/rival < 1.0.
- Secondary (no decision): PARTIAL and FAIR+PARTIAL solves; pooled with pool10-late for dev70 vs CC (descriptive).

**Budget.** ~318 trials at ~$0.02 + interview: expected ~$7; cap $9 (gateway audit prices, Haiku 5.5 $0.10 /
$0.01 cached / $0.50 per M). Preflight: none (dev70 and CC ran clean in pool10-late; OpenCode ran on this lane in
pool9) — instead B1 is checked before B2 starts. Amended before any run (Codex review): preflight = UNFAIR id 609
(not in the run set), 1 attempt per arm; S1/S2 use FAIR tasks only and need wall times for all of them.
