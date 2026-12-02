# Pre-registration: cm12g — `--code-mode` on/off, free GLM ($0)

Written 2026-12-02 before the run. Why: duel12g's time analysis showed KaroX is slower than OpenCode (wall 1.41x). The gap is model time from more steps (+16% calls) and bigger per-step payloads, not tools or generation speed. V1 showed that cutting verification costs solves.

`--code-mode` offers `run_code`: one Python program makes several tool calls in one step. That cuts steps without asking for less verification. It is a general mechanism with no task-specific rule. It has never been A/B'd on the bench.

**Tasks.** The 36 FAIR ids of pool12, which became a dev pool after duel12g (no longer blind):
704 705 707 716 725 726 730 731 734 737 742 743 745 748 753 755 758 768 771 773 774 775 776 778 782 784 788 792 793 796 797 802 804 805 806 810.

**Arms.** Both use wheel dev78 and run side by side in one job per task.
- karox6: shipped defaults.
- karox6b: `--code-mode`.

Run settings: upstream dahl2 (GLM-5.3-Flash), 1 attempt, parallel 4 (the free lane overloads at 12; see duel12g).

**Validity.** trio_report.py rules apply; void tasks are dropped for both arms.

**Primary (both must hold).**
1. Agent wall time: the geometric mean per task of code-mode / default is <= 0.85.
2. Solves: code-mode >= default - 1 on valid tasks.

**Reported.**
- model calls;
- input/output tokens;
- run_code use (calls, share of steps);
- test seconds;
- per-task solve flips.

**After a pass.** A pass is a dev result only. It still needs a fresh audited holdout before code-mode becomes the default (no-overfitting rule).
