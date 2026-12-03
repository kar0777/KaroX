# Pre-registration: acceptance oracle v2 (a new experiment, not a rescue of v1)

Written 2026-12-03, before any v2 output was produced or read.

- v1 failed its gate on pool12 (recall 57%, false flags 32%), and that verdict stands. See prereg_oracle_audit.md and PROGRESS.md.
- The design comes from a consultation on v1's errors: Codex gpt-6.2-sol, Gemini 4 Neon and a Claude subagent (karox-strategy-20261202/r_oracle2_*.md).
- What is already known from v1: false flags come from broken test lines masked at HEAD, assertions on things the task leaves open, and scorer bugs. Dropping tests that fail on every candidate cuts false flags but kills frontier recall, so it is not used at runtime.

## Step 0: model-less (0 model calls) — harness runner and free filters on the v1 suites

**Harness runner.** It replaces `run.sh`. Pytest runs the oracle's own test files with a probe plugin. Per test, the plugin records:
- outcome (passed / failed / error / skipped);
- exception type and message;
- the test-file line where the failure surfaced, and whether the raising frame is inside the test file;
- the executed statement lines of the test.

A test that fails on a candidate is re-run once; if it passes on the re-run, it is flaky and abstains.

**Scorer fixes (apply to every row below):**
- A status of error, absent or skipped on a candidate means abstain, not flag.
- Tasks without a suite stay in the denominators: recall 0 on failed diffs, no flag on solves.
- Kept tests: F2P = failed at HEAD with a non-ERROR outcome; P2P = passed at HEAD.

**Primary filter M ("movement"), decided per failing kept F2P test on a candidate:**
- The candidate fails at the same test line as at HEAD, or at an earlier one → BLOCK. The behaviour did not move.
- The candidate fails at a later line than at HEAD → ABSTAIN. The candidate fixed what HEAD showed; the later line was never validated at HEAD.
- P2P tests that pass at HEAD and fail on the candidate → BLOCK.
- A diff is flagged if any test BLOCKs.

**Secondary rows** (reported, not gated):
- **M-assert**: as M, but a later-line failure still blocks when it is an AssertionError raised in the test file.
- **R (right reason at HEAD)**: drop an F2P test whose HEAD failure is NameError, SyntaxError, UnboundLocalError or fixture-not-found.
- **M+R**.
- **Plain** (corrected scorer only).

**Metrics:**
- task-weighted recall and false flags, as in v1, plus pooled counts and bootstrap CI;
- frontier recall on pool11 610, 615, 627, 654, 658, 677 and 694, with every attempt in the denominator.

**Gate to adopt M in v2.** pool12 false flags ≤10%, and pool12 recall loss vs Plain ≤8 pp, and pool11 frontier recall ≥ Plain frontier − 10 pp.

## Step 1: spec arbiter — 1 short GLM call per (task, failing test), only when a test BLOCKs

**Inputs:** task text, test source, HEAD failure, candidate failure. It never sees the hidden tests.

**Output (JSON):**
- `DEFECT` with a verbatim quote from the task text (or `file:line` of HEAD repo code) of the violated requirement; or
- `OVERSPECIFIED`.

The harness verifies the quote is a substring of the task or the cited line. A missing quote or a failed check means abstain.

**Gate** (on the step-0 survivors, pool12): false flags ≤5% at recall ≥45%; pool11 false flags ≤3%; frontier ≥3/7 tasks with a majority of attempts flagged.

## Step 2: oracle v2 prompt (GLM author, fresh suites on pool12 and pool11)

**Prompt changes:**
- 1-3 behaviour tests on the public API only, one behaviour per test (example → assertion; no actions after an expected-failing assertion).
- Each assert is tagged STATED / DERIVED with a verbatim quote or a `file:line`; GUESSED assertions are forbidden.
- A control test that passes at HEAD and uses the same fixtures and helpers.
- No run.sh. The runner, step 0's filters and step 1's arbiter apply as frozen.

**Gate:** coverage ≥90%, false flags ≤3% on pool12 and pool11, recall ≥50% on both, frontier ≥4/7.

## Step 3 and later
- The live mechanism is built only after step 2 passes.
- Step 3: paired arms on pool12 — baseline, an equal-budget extra turn, and the oracle. Gate: +5 pp vs both controls, ≤1 broken solve, wall ≤ +10%.
- Step 4: pool13, run once.
- Each step's numbers go to PROGRESS.md, including failures.

## Clarifications after code review (Codex gpt-6.2-sol), before any step-0 aggregate was computed
- Kept tests use the first HEAD run only, as written above. The second HEAD run is reported as a diagnostic.
- A candidate test counts as failing only if its re-run also fails. A re-run that errors or loses the test means abstain.
- Under M, a failure line that is unknown on either side means abstain.
- `oracle_applied=False` means abstain for that candidate.
- Tasks without a suite (no oracle trial, no test file, build failure) keep all their bundle attempts in the denominators: no flag.
- Frontier recall counts every archived attempt, unapplied ones included (as no flag).
