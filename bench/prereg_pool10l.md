# Pre-registration: pool10-late — dev68 (shipping) vs dev70 (main) vs Claude Code, in batches

Written 2026-11-28 before any run on these tasks. pool10 (prereg_pool10.md) was void: the API usage limit was hit
mid-run and ids 530-607 never got a real run (trajectories unread). This run uses only those ids.

**Pool.** The FAIR ids of pool10 with id >= 530 (labels fixed in `fair_pools.json` before pool10 existed) whose
outcome was never seen: 530 545 546 547 551 552 557 564 565 566 570 571 572 574 575 576 577 579 584 586 587 588 591
592 593 597 598 600 603 (29). Excluded: 532 533 534 535 539 540, scored in the void run's descriptive clean subset.
PARTIAL/UNFAIR/DISPUTED are not run (budget; the decisions are FAIR-only).

**Arms (side by side per task, one job).** karox6 = 6.0.0.dev68 (shipping), karox6b = 6.0.0.dev70 (main 2d89b36:
dev68 + 35 commits, mostly TUI/hooks/skills/vision/page_screenshot; bench-relevant: model catalog download in a
daemon thread, retry loop up to 3 recoveries per step, headless tool lines), claude_code. Haiku 5.5, anthropic
lane, 2 attempts, parallel 10 (one run at a time: the org concurrency limit).

**Batches.** Seeded shuffle (seed 20261128) into three batches, run one after another; each is downloaded and
checked before the next starts:
- B1: 546 551 552 557 565 566 574 576 598 603
- B2: 545 564 570 571 577 579 584 586 591 597
- B3: 530 547 572 575 587 588 592 593 600

**Between batches (infra only, never outcomes).** Continue unless one of: a trial with no successful model call,
any "usage limit" failure, > 5% of calls failing for good, an arm version mismatch, or spend above the cap.
Outcome numbers per batch are printed as telemetry but no decision or stop depends on them before B3 ends.

**Decisions (all three batches pooled; estimators as prereg_pool9.md: per-task mean over attempts, paired
bootstrap over tasks, 10 000 resamples, seed 1). A task lacking a verifier reward for any arm is dropped for all.**
- **C (ship dev70):** dev70 replaces dev68 iff the lower 95% CI bound of the FAIR solve difference (dev70 - dev68)
  > -0.08 AND cost/solve ratio <= 1.10 AND geometric wall ratio <= 1.10. (A non-inferiority check: dev70's changes
  target the TUI, not the agent loop.) Otherwise investigate before shipping.
- **A1 / A2 (dev68 vs CC):** A1 leading on solves iff the lower CI bound of the FAIR solve difference > 0; A2
  cheaper iff the upper CI bound of the cost/solve ratio < 0.85. Secondary: the same for dev70 vs CC, p50/p90 wall,
  pooled with the pool10 clean subset (descriptive only).

**Then R2 (same day, if the main run is valid and budget remains):** dev70 + opencode_v2 (OpenCode V2 2.3.2) on
the same 29 ids, 2 attempts, same batching. O1/O2/O3 as prereg_pool10.md R2 with dev70 in place of dev68.

**Budget.** Haiku 5.5 at $0.10 / $0.01 cached / $0.50 per M tokens. Expected main ~$5.5 (174 trials x ~$0.03),
R2 ~$2.5. Caps: main $9, R2 $4 (gateway audit prices incl. interview). Preflight: 1 task x 3 arms x 1 attempt.
Telemetry per batch: solves, cost, tokens (input/cached/output), wall p50/p90, 429 and failure counts by reason,
void trials, running spend.
