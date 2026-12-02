# Pre-registration: blind acceptance-oracle audit ($0 offline, free GLM)

Written 2026-12-02, while stage A was running and before any oracle output was read.

## Why
A multi-agent strategy review chose this mechanism (strategy dossier karox-strategy-20261202; Codex gpt-6.2-sol, Gemini 4 Neon, Devin SWE-2.1, plus a hostile Codex critique).
- On Haiku, selection has a ceiling of +1-3 pp.
- The lead must come from FAIR tasks no CLI solves. 7 of the 10 such tasks in pool11 are recoverable from the repository; agents fix the first visible failure and miss a dimension the repository reveals.
- Static diff review already failed: 10% recall, 29% false flags.
- Hypothesis: an executable acceptance suite, written blind (task + repository at HEAD only, never the patch), catches incomplete patches that the agent's own checks accept.

## Mechanism under test (offline)
A KaroX 6 dev79 session on GLM-5.3-Flash (dahl2) gets `data/oracle_prompt.md` plus the original task text. It writes `test_karox_oracle.py` and `.karox_oracle/run.sh` and does not modify source. These are the stage A runs:
- `oracle12`: pool12 FAIR, 36 ids;
- `oracle11`: pool11 FAIR, 39 ids.

Stage B (`oraclegrade.yml`, model-less) runs the suite at HEAD and on every archived final diff of the same task:
- pool12: duel12g, duel12gr, duel12g2 (KaroX, OpenCode, Claude Code on GLM), 219 trials;
- pool11: p11b1-4 (the same three CLIs on Haiku), 234 trials.

## Scoring rules (fixed now)
**Kept tests**, using each test's status at HEAD:
- FAILED → F2P.
- PASSED → P2P.
- ERROR or absent → dropped.
- Exception: if HEAD has no per-test status because collection failed with an ImportError or AttributeError (the new API is missing), every test seen on any diff counts as F2P.
- A suite with no kept test is "missing".

**A diff is flagged** if any kept F2P test or any P2P test is not PASSED on it. Excluded and counted: void trials, and diffs that fail to apply.

**Metrics**, scored per task: each task counts equally, and solved and failed diffs are scored separately within it.
- Coverage: share of tasks with a usable suite.
- Recall: flagged failed diffs / failed diffs, averaged over tasks that have a failed diff. A missing suite counts as recall 0.
- False flag: flagged solved diffs / solved diffs, averaged over tasks that have a solved diff.
- Also reported: pooled per-diff numbers, a task bootstrap 95% CI, and pool12 (GLM oracle on GLM diffs, same model) and pool11 (GLM oracle on Haiku diffs, cross-model) separately.
- Frontier: recall on the 7 FAIR-confirmed never-solved pool11 tasks (610, 615, 627, 654, 658, 677, 694).

## Gates
- **Build the live mechanism** (a hidden suite, then grounded repair in a frozen-incumbent candidate) only if pool12 meets all three: coverage >= 85%, recall >= 50%, false flag <= 10%.
- **Promising-but-redesign band**: recall >= 40% and false flag <= 15%. Then iterate the oracle prompt on pool12 only. Each iteration is a new pre-registration.
- **Otherwise**: the mechanism is rejected.
- Static review baseline for comparison: recall 10%, false flags 29%.
- Even after a pass, the live mechanism must still beat an equally budgeted extra repair turn, on blind pool13 with paired arms.
