## 2026-11-29: V1 speed screen (bench/prereg_v1_speed.md) — REJECT: 29% faster but -8.9 pp solves
- $0 first: KaroX makes fewer model calls than CC/OC (median 14 vs 16/18 per trial) with the same model time, and
  no per-command overhead (trivial commands 0.01 s vs CC 0.05 s); the gap is tool time. Counterfactual: capping
  every wait at 120 s with zero replacement cost would still leave 1.09x vs OpenCode, so the wait cap is not the
  lever; the choice of tests is.
- Runs v1s1 46242361299 + v1s2 46247473392: dev70 vs dev70 + the 2026-11-14 V1 wording ("keep verification
  proportional ... a wider test run at most once ... do not wait on long background runs"), 45 dev tasks where
  KaroX had waited >= 120 s, 2 attempts, both gates PASS, 0 failed calls.
- Geo wall V1/dev70 0.71 [0.62, 0.81] (p50 221 vs 341 s), but solves 19.5 vs 23.5 of 45: -8.9 pp [-15.6, -3.3];
  cost/solve 1.07x. -> REJECT. On these tasks the broad test runs buy solves: speed via less verification costs
  correctness. Harness speed tuning by prompt stays stopped; a speed win needs a cheaper way to get the same
  verification (e.g. faster test selection), not less of it.
- Spend $3.72 (dev70 1.66, V1 1.47, interview 0.59). Session total at audit prices: $11.73.
- Dev task sets for future A/Bs: bench/dev_sets_p10l_p11.json — "disc" (19 tasks where KaroX's solve rate is
  mixed or differs from a rival by >= 0.5) and "long" (45 tasks with a >= 120 s wait).

## 2026-11-29: pool11 trio (bench/prereg_pool11.md) — KaroX dev70 does not lead; ties on solves, slower than OpenCode
- Preflight pf11 (UNFAIR id 609, 1 attempt): all three CLIs clean, exact versions, $0.032. Runs p11b1 46196339832,
  p11b2 46200839773, p11b3 46202965939, p11b4 46206179409 (one at a time, parallel 10, 6 trials per runner for
  every arm): 53 tasks (39 FAIR + 14 PARTIAL) x 3 arms x 2 attempts, all infra gates PASS, 0 dropped, 51
  concurrency 429s (all retried), 0 usage-limit failures.
- FAIR solves: dev70 26.5/39, Claude Code 28.0, OpenCode 28.0 (PARTIAL 1.5 / 1.0 / 1.5 of 14).
  cost/solve FAIR $0.0164 / $0.0191 / $0.0167; wall p50 174 / 143 / 143 s, p90 789 / 825 / 715 s.
- dev70 - CC: -3.8 pp [-10.3, +1.3]; cost/solve 0.86x [0.72, 1.02]; geo wall 1.10x [0.94, 1.27] -> L1 NO, K1 NO, S1 NO.
- dev70 - OC: -3.8 pp [-9.0, +0.0]; cost/solve 0.98x [0.84, 1.15]; geo wall 1.24x [1.02, 1.52] -> L2 NO, K2 NO,
  S2 NO (KaroX is slower than OpenCode at the same runner load).
- Only 4 of 39 FAIR tasks discriminate (35: all arms the same; 25 all 2/2, 10 all 0/2); KaroX behind on 616, 673,
  688, ahead on none. Too few to learn a fix from without overfitting.
- Pooled with pool10-late (descriptive): dev70 vs CC FAIR 46.5 vs 44.5 of 67 tasks (+3.0 pp): a tie.
- Speed telemetry (pool10-late, cmd_time.py): same number of test runs per trial as CC (~5), but KaroX lets long
  ones finish: per arm ~11 test runs > 300 s vs CC's 2 (CC's Bash stops at 120 s by default). Prior wait-cap A/Bs
  (wait30, wait57) did not convert this into speed (the model polled instead), so no new A/B was run.
- Spend pool11 $4.61 (dev70 1.26, CC 1.67, OC 1.38, interview 0.30); with pool10-late $3.37 and preflights:
  $8.01 at audit prices this session (+ task 545's lost runner, unmeasured).

## 2026-11-28: pool10-late (bench/prereg_pool10l.md) — dev70 ships; dev70 ties-or-beats CC at 0.57x cost, slower
- Runs p10l1 46179587952, p10l2 46185432436, p10l3 46191346683 (one at a time, parallel 10): dev68 vs dev70 vs
  Claude Code 2.1.329, Haiku 5.5, 2 attempts, 29 fresh FAIR pool10 ids in 3 seeded batches; all infra gates PASS
  (3 concurrency 429s, retried; 0 usage-limit). Task 545 dropped for all arms (its runner died, no artifact).
- FAIR solves (28 tasks): dev68 18.0, dev70 20.0, CC 16.5. cost/solve $0.0253 / $0.0217 / $0.0382.
- **C (ship dev70): SHIP.** dev70 - dev68 +7.1 pp [-5.4, +21.4]; cost/solve 0.86x [0.64, 1.13]; geo wall 1.04x.
- **A1 (dev68 leads CC): NO** (+5.4 pp [-8.9, +17.9]). **A2 (cheaper, upper < 0.85): NO** (0.66x [0.50, 0.93]).
- Secondary dev70 - CC: +12.5 pp [+0.0, +26.8], cost/solve 0.57x [0.40, 0.80]. Wall: KaroX slower than CC on the
  same runner load (dev68 1.33x [1.15, 1.58], dev70 1.38x [1.07, 1.87]): speed is the open weakness.
- Spend $3.37 at audit prices (dev68 0.91, dev70 0.87, CC 1.26, interview 0.33) incl. preflight pf10l $0.012.
- R2 (dev70 + OpenCode on these ids) replaced before it ran by the pool11 trio (prereg_pool11.md): all three CLIs
  under the same runner load, on a new fresh pool.

## 2026-11-28: pool11 collected and audited
- collect_fresh windows 2026-04-10..05-10 (90 candidates, 49 RED/GREEN-valid) and 2026-03-10..04-10 (94, 44):
  night ids 608-700 (bench commit fa674b9), frozen in pool11_frozen.json. Blind fairness audit, Codex gpt-6.2-sol +
  gpt-6.1-sol, merge rule as pools 7-10 (637 re-asked: the first 6.2 pass skipped it): 39 FAIR / 14 PARTIAL /
  39 UNFAIR / 1 DISPUTED.

## 2026-11-27: pool10 (bench/prereg_pool10.md) — INVALID: Anthropic API usage limit reached mid-run
- Runs 45940508653 (tag p10: dev68 + dev69 + CC) and 45940511720 (tag p10oc: dev68 + OpenCode), 114 fresh tasks
  x 2 attempts, launched in parallel. From 04:35 UTC the API returned "concurrent requests across all models exceeded"
  (581 + 2 calls; retried) and from 05:33 UTC "You have reached your specified API usage limits. You will regain
  access on 2026-12-01 00:00 UTC" (2054 + 754 calls): 368 of 678 main-run trials ended within 30 s. The
  pre-registered decisions C/A/O are void (not a model result). No re-run possible before 2026-12-01.
- Descriptive only, tasks with no usage-limit failure (49 main / 48 R2; early ids, biased to quick tasks; 20 / 19
  FAIR): dev69 - dev68 -5.0 pp [-15.0, +5.0], cost/solve 1.21x, geo wall 0.95x [0.86, 1.06] -> no sign dev69 beats
  dev68 on fresh tasks (dev68 stays shipping). dev68 - CC +10.0 pp [0.0, +22.5], cost/solve 0.56x. R2 same-load:
  dev68 - OpenCode +5.3 pp [0.0, +13.2], cost/solve 0.89x [0.73, 1.02], geo wall dev68/OC 1.19x [1.00, 1.43].
- pool9 check for the same failure: 326 concurrency 429s spread over all arms (karox6 86, karox6b 96, CC 137), no
  agent stream ended on one (retried) -> pool9 verdicts stand, with that caveat on wall time.
- Lessons: never run two Anthropic hard12 runs at once (20 jobs x 6 trials exceed the org concurrency limit);
  check remaining API budget before a large run. pool10 tasks 530-607 never got a real run; usable later as a
  fresh holdout (trajectories unread). Spend this run ~$9.0 (gateway audit prices incl. interview).

## 2026-11-27: sibling-note idea — $0 offline check fails, not built
- Council r4: Codex picked "after the first source edit, git-grep identifiers of the hunk outside the file and attach
  <= 6 snippets"; Devin (r8) predicted it misses same-file siblings and proposed a same-state rule (sibling methods
  sharing a seed, callers of the enclosing function, external definitions of rare helpers).
- Offline check (karox6-bench-data/scripts/sib_check.py, repos at base commits, first source hunk of the final
  agent.diff as the first-edit proxy, 248 KaroX trials of the s69 dev run): relevant = the note points at a gold-patch
  symbol the agent left untouched. Codex rule: relevant 0/58 failed trials with missed gold symbols, fires on
  107/157 solved. Devin rule: relevant 12/58 (5 of 19 tasks), fires on 95/157 solved. Below Devin's own bar
  (>= 50% of incomplete losses) and noisy on solved trials -> not built; no paid run spent.

## 2026-11-27: pool9 extension (bench/prereg_pool9_opencode.md) — OpenCode on Haiku ties KaroX on solves and cost
- Pilot ocpil (dev tasks 75,76,78): 3/3 trials with rewards and gateway cost lines -> gate passed. Run 45912362507
  (tag p9oc): OpenCode V2 2.3.2, Haiku 5.5 via the same anthropic gateway, pool9 x 2 attempts; 123 valid (456 drop).
- O1 (dev65 leads OC on solves): NO. FAIR 40.5 vs 40.0, +0.9 pp CI [-6.5, +8.3]; ALL 45.5 vs 46.0.
- O2 (dev65 cheaper): NO. cost/solve $0.0282 vs $0.0287 = 0.99x, CI [0.88, 1.10].
- Wall: OC agent time mean 212 s, median 90, p90 435 vs dev65 411 / 146 / 1161 — NOT comparable: the main run had
  6 concurrent trials per runner (3 arms x 2 attempts), the OC run 2 (n_concurrent_trials = arms x attempts), so
  test commands ran on a less loaded runner. A fair speed comparison needs OC with the same per-runner load.
- Reading: on fresh FAIR tasks KaroX, Claude Code and OpenCode solve the same (~75%); KaroX and OpenCode cost the
  same and ~1/3 less than Claude Code. "Number one" is not established. Spend $3.59 (+ pilot $0.04).

## 2026-11-27: dev69 speed screen (bench/prereg_dev69_screen.md) — GO to a fresh-pool confirmation
- Run 45913961216 (tag s69): dev65 vs dev69 (= dev68 + "do not pipe through tail/head merely to shorten; search
  the saved log" + shell/job_output inline caps 30k -> 12k chars), 62 scr66 dev tasks x 2 attempts, Haiku 5.5;
  all 62 tasks valid (task 210's artifact needed a separate download).
- Geometric wall dev69/dev65 0.858, CI [0.726, 0.996] (rule <= 0.90 and upper < 1.0: met, barely); solved attempts
  75 vs 82 (rule >= 72: met); cost/solve 0.82x (rule <= 1.05x: met). Wall mean 483 / 435 s, median 210 / 149 s,
  p90 1521 / 1119 s. Spend $3.69 (dev65 1.951, dev69 1.743) + interview.
- Dev pool, not a holdout: confirmation on a fresh pool (pool10) against the new shipping dev68 and Claude Code.

## 2026-11-27: pre-registered pool9 (bench/prereg_pool9.md) — dev68 ADOPTED; dev65 ties Claude Code on solves at 0.66x cost/solve
- pool9 = 124 fresh tasks (ids 370-493, windows 2026-07-10..09-10), labels 55 FAIR/29 PARTIAL/39 UNFAIR/1 DISPUTED
  fixed before the run. Run 45909555070 (tag p9d68): dev65 + dev68 + Claude Code 2.1.329 side by side, 2 attempts,
  Haiku 5.5. Task 456 lost to infra (runner Docker daemon died, no trials): 123 valid, 54 FAIR valid.
- A1 (dev65 leads CC on solves): NO. FAIR solves (mean over attempts, summed) dev65 40.5, CC 40.5: +0.0 pp,
  95% CI [-6.5, +6.5]. ALL 45.5 vs 46.0.
- A2 (dev65 cheaper): YES. cost/solve FAIR $0.0282 vs $0.0431 = 0.66x, CI [0.55, 0.80].
- B (adopt dev68): ADOPT. Geometric wall dev68/dev65 0.897, CI [0.82, 0.98]; mean-wall ratio 0.87 [0.75, 1.00];
  FAIR solve diff -1.9 pp, CI [-6.5, +2.8] (margin -8); cost/solve 0.96x. Wall per trial mean 411 / 359 / 336 s,
  median 146 / 137 / 119 s, p90 1161 / 947 / 898 s (dev65 / dev68 / CC).
- Reading: on 54 fresh FAIR tasks KaroX solves as many as Claude Code for two thirds of the price; the pool6-8
  solve leads did not hold on this larger pool. dev68 (waiting-tool text only) cuts the long tail (p90 -18%).
- Spend $12.258 (dev65 3.417, dev68 3.125, CC 4.273, interview 1.443). Evaluation: scripts/eval_pool9.py ->
  runs/p9d68_eval.txt.


## 2026-11-26: pre-registered pool8 (bench/prereg_pool8_dev67.md) — dev67 NOT adopted; dev65 beats Claude Code
- pool8 = 49 fresh tasks (ids 321-369, 2026-09-10..10-01), labels 24 FAIR/12 PARTIAL/12 UNFAIR/1 DISPUTED fixed
  before the run. Run 45889673914 (tag p8d67): dev65 + dev67 + Claude Code side by side, 2 attempts, Haiku 5.5.
  Task 340 lost to infra (job produced only gateway logs, no trials); 48 valid.
- PRIMARY FAIR (23 valid): solved attempts dev65 25, dev67 23, CC 22; cost/solve $0.0187 / $0.0236 / $0.0289.
  dev67 - dev65 = -2, cost/solve 1.27x -> KEEP dev65 (dev67/dev66 prompt edits not adopted).
- Secondary: dev67 vs CC 23 vs 22 at 0.82x ("number one" rule passes for dev67 but it loses to dev65).
  dev65 vs CC (not pre-registered as a decision): FAIR 25 vs 22 at 0.65x cost/solve; ALL 30 vs 24 at 0.73x.
  Wall per trial median 160 s / 179 s / 140 s, mean 401 / 402 / 289 s (KaroX long tail remains).
- Reading: the scr66 +5 on a dev pool did not transfer to fresh tasks; prompt rules lifted from 9 losses
  (even when phrased generally) added cost without solves. Devin SWE-2.1 attribution of scr66 changes: mostly
  sampling noise; one harm (strict "unverified case is not fixed" pulled an agent into a pre-existing bug).
- Spend $5.141 (dev65 1.445, dev67 1.462, CC 1.594, interview 0.640). Evaluation: scripts/eval_pool8.py ->
  runs/p8d67_eval.txt. Session total since 2026-11-26 morning ~$12.1; overall ~$25.

## 2026-11-26: dev66 screen (bench/prereg_dev66_screen.md) — NO-GO by its cost cap
- Run 45876179786 (tag scr66): dev65 vs dev66 side by side, 62 dev FAIR tasks x 2 attempts, Haiku 5.5, all 248
  trials with a verifier reward. Solved attempts dev65 76 vs dev66 81 (net +5, rule >= +4: met); cost $1.886 vs
  $2.117 = 1.12x (rule <= 1.10x: MISSED) -> NO-GO, dev66 not adopted. Cost per solve 0.0248 vs 0.0261 (1.05x).
  Tasks better 6 (76,110,124,150,158,210), worse 2 (200,212). Wall median 144 s vs 167 s, mean 479 vs 487 s.
- Spend $4.749 (dev65 1.886, dev66 2.117, interview 0.745 - one long task) > the $4.5 cap written (cap overrun by
  interview calls; reported, not re-run). Evaluation: karox6-bench-data/scripts/eval_scr66.py -> runs/scr66_eval.txt.
- Lesson: the screen used an ad-hoc total-cost cap although the project objective is cost per solve; the next
  test (fresh pool8) is pre-registered on cost per solve before any pool8 data exist.

## 2026-11-26: dev66 candidate (branch steps/dev66) from Devin SWE-2.1 failure analysis
- Devin SWE-2.1 Max (free) analysed each of the 10 dev-pool tasks Claude Code solved and KaroX failed (dev54-dev61
  runs; condensed traces in karox6-bench-data/work/devin): 8 incomplete fixes (missed writer/copy/branch, step
  order, interaction with another operation on the same state), 3 probe errors dismissed as "separate", 2 broken
  self-made .venv left for the verifier, 1 "minimal change ... finish" stall notice narrowing the fix.
  Gates already tried (finish_gate 0/100 verdicts changed, blind reviewer 1/10) were excluded from proposals.
- Synthesis: Codex gpt-6.2-sol and Devin; Devin's critique of the first draft caught an exemption that excused
  the target bug ("unless the original code fails the same way") -> removed. Prompt cap 600 -> 660 words.
- Timing analysis of 2 slow trials: 1556 s / 1800 s were 600 s waits on suites piped to `tail` ("(no new output)").
  dev66 adds advice-only notes for silent running commands (no caps; caps were not adopted twice).
- Wheel dev66 built, smoke OK, free replay green; screen pre-registered (bench/prereg_dev66_screen.md), not run
  yet: needs the user's approval for ~$3.9.

## 2026-11-26: pre-registered pool7 (bench/prereg_pool7_dev65.md) — dev65 native vs Claude Code, Haiku 5.5
- pool7 = 52 fresh tasks (ids 269-320, window 2026-10-01..10-20). Fairness: two blind Codex auditors (gpt-6.2-sol,
  gpt-6.1-sol; each 10/12 vs Neon on pool5 calibration) -> 27 FAIR / 9 PARTIAL / 14 UNFAIR / 2 DISPUTED, fixed
  before the run. SWE-2.1 Max could not finish an 11-task batch in 585 s (prints only at the end): replaced.
- Checks: free replay dev65 in 3 pool7 images (basics + code) green; paid preflight on id 141 all PASS ($0.012).
- Run 45799935776 (tag p7d65), 52 x 1 attempt, 104/104 trials with a verifier reward, telemetry all PASS.
- PRIMARY FAIR (27 valid): dev65 14 vs CC 15, cost/solve $0.0280 vs $0.0306 (0.91x) -> **FAIL** (needs > and
  <= 0.85x). Paired CI [-14.8, +7.4] pp: a tie within noise. Only 4 discordant tasks in all 52 (FAIR 294, 299
  dev65 only; FAIR 291 and PARTIAL 316 CC only). ALL 52: 17 vs 17, cost $0.740 vs $0.940 (dev65 21% cheaper).
  Wall time per trial: median 112 s vs 110 s, mean 309 s vs 202 s.
- Reading: on fresh tasks dev65 = Claude Code in solves and is ~20% cheaper; the pool6 win (22 vs 20) did not
  reproduce as "more solves". pool7 trajectories stay unread (holdout).
- Spend: run $1.849 (KaroX $0.740, CC $0.940, interview $0.168) + preflight $0.012. Evaluation:
  karox6-bench-data/scripts/eval_pool7.py, output runs/p7d65_eval.txt.

## 2026-11-24 night: H4 "auto-run existing tests of touched modules" — $0 gate fails
- scripts/regress_audit.py (bench-data): for dev61's 40 pool5 failures, graded tests NOT PASSED that are in the
  validated P2P set (passed on base AND after gold) = regressions an existing-test run could catch.
  11/40 failures break >= 1 P2P test; in 6 of them the agent already ran that test file (saw it, still failed).
  Unseen: 5 (iceberg-4317, tox-4452, conan-20530, otel-5579, dbt-1728); only 2 of those fail on P2P alone
  (iceberg 6/6, tox 2/2) — the rest also miss F2P. Ceiling ~2 flips (gate >= 5) -> NO-GO, no paid run.
  (An earlier name-match count "13/40 pre-existing" was wrong: it counted tests the PR modified.)

## 2026-11-24 night: council 19 — stop paid tuning on pool5
- Codex + Neon agree: solve headroom on pool5/Haiku is ~13-15 scattered inferable tasks; ship dev61, no more
  paid pilots on this pool; next solve measurement on a harder pool or another model. Both proposed one last
  $0 cost audit and one solve audit; all fail:
  - cost (scripts/cost_breakdown.py, output_cap_replay.py on dev61 pool5, $1.198): uncached 30% / cache 34% /
    output 37%; exact duplicate tool outputs 0%; capping outputs at 2k/4k/8k chars saves <= 9%/6%/3% (upper
    bound, ignores harm); cache-miss steps ~11%. Gates 8% (Codex, dedup) / 20% (Neon) -> NO-GO.
  - reproduction-before-first-edit: dev61 already reproduced a failure before its first edit in 19/40 failed vs
    7/31 solved trials (inverse correlation). Of the 15 inferable/explicit failures, 9 lacked a repro, but only
    cyclopts-1053 is a wrong-approach case a plain repro could catch (rest are missed siblings/edges)
    -> 1 << gate 5 -> NO-GO.
- No paid run tonight after the dev62 pilot. Spend today stays $10.83.

## 2026-11-25: fair pool + fresh-context reviewer ($0)
- Fair-pool audit (Neon, blind to outcomes; scripts/fair_bundles.py, work/fair/*.jsonl): each task FAIR /
  PARTIAL / UNFAIR by whether the F2P tests' specifics are obtainable from the issue + repository.
  pool5: 38 FAIR / 8 PARTIAL / 26 UNFAIR. Calibration on pool5 outcomes: FAIR solved dev61 28/38, dev56 22,
  CC 24; PARTIAL 1/8 each; UNFAIR dev61 2/26, CC 1/26 -> classifier is predictive. pool6: 26/12/18.
  Decision: comparisons from now on are scored on FAIR tasks (the rest measured luck/noise).
- H4 revisited on FAIR failures: most "broken P2P" tests were ADDED by the PR (pass on base, absent for the
  agent); truly pre-existing broken tests only in iceberg-4317 and a2a-1420 (agent saw and rewrote the test)
  -> still NO-GO. (The 11/40 figure above over-counted for the same reason.)
- PRE-REGISTERED (before results): blind fresh-context review of dev61's 38 FAIR final diffs (Neon proxy with
  repo access at base, issue + diff only). GO for a Haiku-reviewer replay only if it names the actual missed
  behaviour in >= 5/10 FAIR failures AND flags <= 4/28 solved diffs as MISSED.
- RESULT (Neon ran out of credits mid-run; same blind prompt given to Codex gpt-6.2-sol with repo access):
  names the missed behaviour in 1/10 FAIR failures (a2a-1476), flags 8/28 solved diffs as MISSED. Gate
  (>= 5/10, <= 4/28) FAILS -> NO-GO for a reviewer/critic pass. Even a strong fresh reviewer does not see the
  edge cases the maintainers' tests probe. On FAIR tasks dev61 is 28/38 (74%) vs CC 24/38 (63%).

## 2026-11-25: 6.0.0.dev63 — CLI bugs found by SWE-2.1 (free Devin model) review + dogfood
- Free Dahl GLM dogfood (run 45612552433, dev61, tasks 141/158/159): iceberg solved but 2262 s of 3550 s
  went to a silent full test suite (`| tail`) and 3 x 600 s job_output waits showing only "(no new output)".
- SWE-2.1 Max code reviews (core/tools, UI/CLI) -> verified and fixed with regression tests:
  Git Bash /d/x paths on Windows resolved to D:/d/x (writes into a parallel tree); PowerShell output
  decoded as UTF-8 while written in OEM (Cyrillic -> U+FFFD; now BOM-less UTF-8, param/using/#Requires
  untouched); background job reads split UTF-8 characters; run_code ignored the run deadline; MCP stdio
  `npx` failed on Windows (no PATHEXT; now resolved with the server's PATH); project-instructions budget
  went negative and kept ~whole second file (up to 1 MB per request). job_output on a running job now
  says "running for N s; M s left in this run". Two SWE-2.1 review rounds on the branch; remaining
  known limits: pwsh prologue after comments/[CmdletBinding()], foreground-timeout handoff can split a
  UTF-8 char once.
- Gates: full suite green on Windows (main venv), ruff, ruff format, mypy clean; wheel built and
  smoke_installed OK (karox 6.0.0.dev63, chat CLI, MCP stdio 7 tools). Bench behaviour change on Linux:
  only the job_output timing text and run_code deadline. Not pushed.
- SWE-2.1 harness audit of all 71 dev61 pool5 sessions (work/swe21/traj_a.out, traj_b.out), measured at $0:
  calls hitting a missing dev tool (ruff/uv/mypy/...) 67 of 1323 steps in 41/71 sessions (~5% steps);
  baseline re-runs (git stash / worktree / git show HEAD) 80 calls in 38 sessions, 10% of wall time.
  Both below the 20% cost gate -> not pursued as bench changes. Most other findings are bench-image
  gaps (missing dev deps, offline hatch/uv), not CLI bugs.

## 2026-11-25: pre-registered pool6 final (bench/prereg_final_pool6.md) — dev63 native vs Claude Code, Haiku 5.5
- Run 45669297097 (tag final63), 56 tasks x 1 attempt, all 112 trials with a verifier reward; telemetry
  checks 395 PASS (provider, version, per-step usage, cache hits on every KaroX trial). Two KaroX trials
  (227, 251) hit the 3430 s time limit (exit 3, status "limit"); counted as normal outcomes (251 solved).
- PRIMARY (26 FAIR, all 26 valid pairs): KaroX 22/26 vs CC 20/26; cost over FAIR $0.313 vs $0.410;
  cost/solve $0.0142 vs $0.0205 (ratio 0.69 <= 0.85) -> PASS. Paired diff 95% CI [0.0, +19.2] pp
  (lower bound touches 0: a win on the pre-registered rule, not a statistically separated one).
- SECONDARY: all 56 KaroX 24 vs CC 21 (CI [0.0, +12.5] pp), cost $0.836 vs $1.104; PARTIAL 1 vs 0;
  UNFAIR 1 vs 1. Mean agent time 380 s vs 281 s (the two 3430 s limits alone add ~122 s to KaroX's mean).
- Spend: run $2.11 (KaroX $0.836, CC $1.104, interview $0.173) + preflight $0.012. Evaluation:
  karox6-bench-data/scripts/eval_final63.py, output runs/final63_eval.txt.

## 2026-11-26 (night): 6.0.0.dev64 — CLI bugs from review + free dogfood
- Codex gpt-6.2-sol review of providers/compaction/review (work/night/rev_prov.out.md): 10 claims, 4 verified
  and fixed with tests: an empty reply stopped by a content filter was retried as "empty response" and then
  misreported (all 4 providers; the empty turn is now dropped and Anthropic never gets an empty message);
  pruning could cut results of the newest tool batch before the model read them; SSE keep-alive lines reset
  the stall timer (stuck answer behind pings hung forever); native transport kept reading after [DONE].
  Not fixed: retry deltas shown twice in the TUI (a retry line separates them), uncounted usage of empty
  replies (2 retries in 5761 bench calls), --review guard races (opt-in, NO-GO feature).
- Free Dahl GLM dogfood dog63 (run 45685383324, pool4 FAIR 122/124/128/130/135/137): 4/6 solved.
  a2a-1456 died on "invalid JSON from server" at the same char on every retry: httpx aiter_lines (and
  splitlines in the MCP client) also split at U+2028/U+2029/U+0085/VT/FF, which JSON may carry unescaped.
  SSE lines now end only at CR/LF/CRLF (tests fail on the old code). Other waste: model-chosen full
  pydicom suites > 20 min (not a harness bug).
- Speed check (dev61 pool5): calls >= 300 s are ~45% of agent time but in ~10% of trials, which solve
  as often as the rest (~50% vs 36%); on pool5 KaroX is faster than CC (279 s vs 406 s). Not pursued.
- Fairness audit of tasks 13-73 (pool0): SWE-2.1 Max is lenient (8/12 vs Neon on blind calibration,
  all misses toward FAIR, 27 empty details); Codex gpt-6.2-sol 11/12. FAIR only when both agree: 28 FAIR,
  15 PARTIAL, 17 UNFAIR, 1 disputed. Total FAIR ids now 124 (pool0 is an old dev pool, not a holdout).
- Gates: full suite green (Windows), ruff, ruff format, mypy clean; wheel dev64 built, smoke_installed OK.
- Targeted Codex reviews after dev64 (work/night/rev_unicode.out.md, rev_parallel.out.md). Fixed (each with a
  test failing on the old code): rg grep dropped matches on lines with U+2028/U+0085; run_code nested calls
  over 64 KiB (asyncio line limit) killed tools.write of a 70 KB file; profile names like "работа" saved as
  invalid TOML; apply_patch could not match the first line of a UTF-8 BOM file; karox_diff returned C-quoted
  non-ASCII untracked names; @file cap cut a UTF-8 character. Known, not fixed (rare or no outcome effect):
  edit on mixed-EOL files when old_string spans a CRLF line normalizes the file; UTF-16 grep context;
  /undo vs a concurrent editor save; apply_patch marking a stale file as observed; POSIX orphan of a
  detached background child on Ctrl+C; bash/run_code edits to files already dirty before the session
  missing from "files changed"; a write in the same batch after the time limit.
- Free Dahl GLM dogfood dog64 (run 45738740180, dev64, tasks 128 + pool0 FAIR 13/40/62): 1/4 solved (GLM
  noise); every run ended normally (no "invalid JSON" crash on a2a-1456 this time), 40 hit the time limit
  amid 429 retries. Dahl reports no prompt-cache hits (provider side). dev65 replay 6/6 green.

## 2026-11-26: aquarium-3d (user's visual task), dev65 vs Claude Code, Haiku 5.5, 2 attempts each
- Run 45759284569 (aqua65), $0.22 total (KaroX $0.077, CC $0.135, interview $0.007); telemetry PASS.
- KaroX 2/2 pages render (canvas, no console/page errors), ~204-280 s agent time, 4 steps: one wasted
  32k-token first reply (all thinking, cut at max_tokens), then one 40 KB write, one edit. Look: tank,
  glass, frame, lamp, gravel, stones, plants, 3 banded clownfish (trial 2 fish smaller and clustered).
- CC 0/2: both ended after ~620 s with "response exceeded the 128000 output token maximum", no file.
- Files for the user: D:/проекты/aquarium-dev65/ (html + screenshots per trial).

## 2026-11-29: audit 26 ($0) + pair1 probe + P2 screen
- Audit 26 (bench/audit26.md): on Haiku 5.5 KaroX / CC / OC tie on solves (pass@1 68/66/72% FAIR); KaroX
  0.57x CC cost, half CC's model time, +129 s/trial on test runs (long suites, stash baselines). Helper
  claims checked against all 218/162 trials; job_output wait bug fixed (e717263). Pass bar pre-registered.
- pair1 (prereg_pair1.md, run 46261174670, $0.11): Haiku judge picks the passing diff of two on 13/19
  discordant tasks (gate >= 14; p = 0.084), 8/11 KaroX-vs-KaroX; position A 39/76; votes almost always 4-0.
  NO-GO: best-of-2 by a same-model judge dropped (even at the gate it would give ~+3.7 pp at 2x cost).
- P2 screen (prereg_p2_baseline.md): B1 run 46261606422 (p2s1, 27 tasks x 2, $2.00, infra PASS): solves
  -1.9 pp [-13.0, +9.3], cost/solve 0.99, geo wall 0.97 [0.67, 1.37]. The line primed MORE baselines (47 vs 39
  trials, 83 vs 71 runs; base time 4222 s vs 3780 s), though more of them targeted. B2 would need ~0.75 for the
  pooled CI to clear 1.0: stopped for futility, REJECT. Lesson: naming a technique in the prompt makes Haiku use
  it more, whatever the sentence says to limit.
- --baseline-check (dev71, commits 4705e95 + 41a2794 after a Codex gpt-6.2-sol review): failing pytest ids
  re-run on the code as the session found it, note appended. GLM smoke bc71g (46273370657, free): notes in
  3/5 trials, 0.5-1 s (one 39 s), classifications hand-checked correct.
- bc71 Haiku screen (prereg_bc71.md, run 46278811955, 20 dev tasks x 1, ~$0.4): stash-style baseline time
  1377 s -> 173 s (0.13x; 13 -> 7 trials), 24 notes; solves 13 -> 14; test time 0.98x (the model spent part
  of the saved time on other test runs); geo wall 0.94, wall p50 254 -> 111 s, mean 285 -> 280 s; cost 0.97x.
  GO by the rule (mechanism endpoint). Not yet a wall win: confirm on the fresh pool (pool12, validating).
- dev72 (391b298): JUnit report so the check fires on filtered pytest output; dev73 (b032ac5): unittest.
  Both Codex-reviewed (gpt-6.2-sol). pool12 built: 110 RED/GREEN-valid tasks, night ids 701-810 (not audited).
- bc72g GLM screen (prereg_bc72g.md, run 46289004122, $0, 21 paired tasks; 2 of 9 jobs died, same tasks lost
  in both arms): stash-baseline 438 -> 44 s, test time 0.61x, geo wall 0.73, solves 13 -> 14, 61 notes (60 after
  `| tail`/`grep`: GLM filters 98% of its pytest runs), 0 junit errors. GO to a <= $1 Haiku check (bc73h).
- bc73h Haiku check (prereg_bc73h.md, run 46300804368, ~$0.87 both arms, 27 paired tasks): solves 18 = 18;
  stash-baseline 1868 -> 1020 s (0.55x; 20 -> 12 trials), test time 0.94x, 49 notes (all after filtered output);
  geo wall 1.24, cost 1.08x; container CPU 1.10x, peak memory geo 1.15x (first run of scripts/cstats.sh).
  NO-GO by the rule (0.55 > 0.5). The wall loss is mostly two iceberg trials (49 -> 564 s, 64 -> 783 s) where
  the feature arm's model ran a broader suite (tests/io, tests/catalog) that hung until the job_output cap;
  one of them had no note at all. Not excluded post hoc; whether --junitxml plays a part is checked next ($0).
- junit1 probe ($0, run 46306997121): both iceberg commands that hung in bc73h's feature arm, same image, the
  arm's final diff, no network, with and without the injected --junitxml: identical output and both hit the
  900 s timeout at the same test. The hangs are the suites' own (network tests), not the feature; the bc73h
  wall loss came from the model's choice to run them. Rule verdict stays NO-GO (no post-hoc exclusion).
- tw74g GLM screen (prereg_tw74g.md, run 46372378506, $0, 27 paired, both arms --baseline-check): solves 16 -> 19
  with --test-watch, test time 0.72x, geo wall 1.08, tokens 1.30x, CPU 1.05x, peak memory 1.00x, 0 plugin load
  failures. One early return, correct (a GCS test hanging without network). Primary endpoint FAILED: waits
  ending with the job still running 420 -> 1049 s; the metric counts productive waits too (the 600 s wait
  before the early return ran 1494 tests). Real gap found: the model's next run, a foreground command with a
  900 s timeout, hung on the next GCS test and got no early return -> dev75 extends it to foreground waits.
- tw75g GLM screen (prereg_tw75g.md, run 46393298415, $0, 26 NEW paired tasks): solves 15 -> 17, test time
  1.23x (primary <= 0.85: FAILED), geo wall 1.02, tokens 1.05x, CPU 1.17x, peak memory 1.00x, 0 plugin load
  failures. 6 early returns (2 trials), all on tests that really kept running (kubeflow pip-install tests
  without network; a repro test that never finished): no false alarm seen; the model killed and narrowed
  each time. Blind waits 947 -> 370 s. Two screens together: solves 31 -> 36 of 53 (within dev noise, +5),
  test time 0.72x / 1.23x. Mechanism sound, time win unproven: no Haiku check earned.
- dev76 (redesign after a Codex + Gemini consult on the tw75g reruns): one block after a finished pytest run:
  totals, each distinct failure cause (message + project frame) unless the visible output shows it, the
  baseline status per test; "pytest did not finish" for a pytest killed before its summary (only once its
  process is gone); the baseline re-run carries the command's outcome-changing options. Two Codex rounds.
- tw76g GLM screen (prereg_tw76g.md, run 46501140601, $0, 24 p2 tasks with >= 5 filtered pytest runs per arm,
  dev75 watch vs dev76 watch): solves 11 -> 13, same-target reruns without an edit 78 -> 63 (0.81x; primary
  <= 0.75 FAILED), test seconds 9161 -> 12108 (1.32x, FAILED; 3 tasks carry +3400 s: one 600 s full-suite
  run each, plus iceberg waiting 600 s more on a GCS test already reported hung), CPU 1.11x, peak memory 1.20x.
  Hand check: the "did not finish" line (1, true: `timeout 400` killed pytest); 49 "not in the code before"
  claims all on tests the model wrote. False lead found: nicegui test_timer tests are order-dependent (pass
  alone, fail in the suite): "passed before" (re-run alone) 29 times, the model chased it 1500 s, unsolved;
  dev75's note had the same flaw. Next (dev77): check "passed before" tests alone on the current code too;
  repeat the hang return with backoff for a test already reported.
- tw77g GLM screen (prereg_tw77g.md, run 46580115209, $0, 24 pool12 tasks seeded, dev77 --baseline-check
  with/without --test-watch): solves 6 = 6 (pass), test seconds 5366 -> 2470 (0.46x; 0.79x without pydicom;
  pass), same-target reruns without an edit 16 -> 21 (FAILED criterion 3; their seconds 599 -> 418), CPU
  0.82x, peak memory 0.91x. Prereg verdict: FAIL (all three required). Hand check: 79 blocks, 27 "not in the
  code before" all on tests the model wrote, no "alone"/"did not finish" claim, 1 early return, correct
  (pydicom test_fetch_data_files hangs without network: the control waited 2400 s blind on the same hang).
  pool12 lines used here are no longer blind.
- Rerun consult after tw77g (Codex gpt-6.2-sol + Gemini 4 Neon, both read every rerun): the +5 reruns were
  noise plus counter artifacts (heredoc/sed edits and `--ignore`/`--deselect` narrowing counted as reruns);
  real reruns 16 vs 15, no misleading block. With the fixed counter (eval_tw76 v2) all four screens agree: the
  watch arm reruns a few more times but for far less time (seconds 1264->707, 619->296, 1138->307, 411->144):
  it reruns the named failing tests instead of the suite. Remaining avoidable reruns: the full list of failing
  tests or a traceback hidden by `(+N more)` / `| tail`, chained pytest runs reporting only the last one, a
  passing run whose summary a filter hid.
- dev78: the plugin keeps every failure's traceback and captured output; KaroX writes all failing ids plus
  those details to a spill file and names it in the block; one block per pytest run of a compound command
  (last 3); a one-line totals block when a filter hid pytest's summary; "(error shown above; raised at f:l)";
  baseline budget round-robin across distinct errors. Codex review: 8 findings, 6 fixed (parallel `pytest &`
  sharing one watch file and teardown output of passing fixtures left).
- tw78h Haiku check (prereg_tw78h.md, run 46617536503, $0.32 + $0.42 = $0.73, 24 fresh pool12 tasks; 801 lost
  in both arms: its artifact upload failed on a `<` in a baseline-tree path -> 23 pairs; 0 usage-limit errors):
  solves 6 = 6; test seconds incl. job waits 3761 -> 2938 (0.78x; pass), bash-only pytest seconds 1496 ->
  2236 (1.49x: the watch arm runs more, shorter pytest commands, 52 -> 72; the control waited 2079 s on one
  nilearn job vs 503 s); same-target rerun seconds 1 -> 445 (criterion 3 FAILED by one briefcase rerun: the
  model reran the whole suite to sort the 73 failing ids into a file although the block named the dev78
  failures file). Prereg v2 counter (buggy: dropped runs with `sed` in the pipe) gave 0 = 0; v3 counter
  (eval_tw76.py: pytest as a path part is no run, an edit in the same command before pytest counts) is used
  from here on. CPU 0.55x, peak memory 1.11x, cost 1.31x. Hand check: 6 "not in the code before" claims all
  true, 5 "passed before" claims real regressions of small runs, no "alone"/"did not finish" claim.
  Verdict by prereg: FAIL (criterion 3). dev79: the failures-file line now says it lists the failing test
  ids one per line first (the model read "traceback and captured output" as a log, not a list).

## 2026-12-02: duel12g — KaroX vs OpenCode vs Claude Code on free GLM ($0)
- Pre-registered in prereg_duel12g.md. Setup:
  - all three CLIs on GLM-5.3-Flash (dahl2);
  - Claude Code reached it through a `claude-haiku-5-5` alias served by GLM;
  - the 36 FAIR ids of the pool12 holdout. Two Codex auditors labelled the 62 unused tasks: FAIR 36, PARTIAL 7, UNFAIR 18, DISPUTED 1.
- Stage 1 (runs 46647964698 and re-run 46689190873):
  - The free lane was overloaded at parallel 12: 429 "model at concurrency capacity, paid accounts first".
  - 19 of 36 tasks had a voided arm: Claude Code quits after its retries or mid-retry, OpenCode ends on a provider error, KaroX times out waiting.
  - The voided tasks were re-run once at parallel 4: 16 of 19 came back clean.
  - Single-attempt score on 32 valid tasks: KaroX 81%, OpenCode 69%, Claude Code 59%. Both CIs were above 0.
- Stage 2 (run 46737452254): 2 more attempts on the 8 tasks where the arms disagreed.
  - Stage-2 attempts only: Claude Code 10/16, OpenCode 9/16, KaroX 8/16. The stage-1 lead was selection noise (regression to the mean).
  - Final, 31 valid tasks, 47 attempts per arm: KaroX 74.2%, OpenCode 72.0%, Claude Code 69.9%.
  - KaroX - OC +2.2 pp, CI [-5.4, +9.7]; KaroX - CC +4.3 pp, CI [-5.4, +14.0]. **Tie** on GLM.
- Wall time (geo mean per task, stage 1 valid tasks): KaroX/OpenCode 1.41x (slower), KaroX/CC 0.77x.
- Clear per-task losses:
  - 758: CC 3/3, KaroX 0/3, OC 0/3;
  - 792: OC 3/3, KaroX 1/3.
  - Read them only under the no-overfitting rule; judge any fix on held-out tasks.
- Lessons:
  - A one-attempt screen overstates leads; only the stage-2 repeats are unbiased.
  - Run the free lane at parallel <= 4.
  - Score CC deaths that end mid-retry as void. duel_score.py does this, plus `--voids` from trio_report and `--add` for stage-2 dirs.
  - The Haiku follow-up is not triggered (no CI excludes 0).
- Speed gap vs OpenCode (duel12g data, $0 analysis; scripts/tool_mix.py in bench-data):
  - Model time is 13.6 h vs 10.1 h. The gap is in the model, not the tools: test seconds are equal (3473 vs 3412) and tool time is lower for KaroX.
  - Generation speed is equal (44 vs 46 tok/s), and narration is equal (57 vs 63 chars per step).
  - KaroX does more, per task:
    - +16% calls;
    - tool arguments +25% per step (bigger heredoc probe scripts: `python -` 208 vs 99, `timeout ...` 161 vs 32);
    - +2.6 test runs and +1.8 searches;
    - a longer edit-iterate loop: median 18.5 vs 12 steps between the first and the last edit.
  - Only 24 self-run `git stash` baseline checks were seen.
  - These are behaviour (prompt) costs that bought no solves on GLM. V1 showed that cutting verification loses solves, so any fix needs an A/B on a dev pool (pool12 is now a dev pool) and a fresh holdout.

## 2026-12-02: cm12g — `--code-mode` on/off, free GLM (prereg_cm12g.md): FAIL, cancelled early
- Wheel dev78, 18 of 36 tasks done when stopped (run 46809622819).
- Solves 14 = 14; 4 flips (2 each way).
- Wall time geo-mean 1.15x (slower); model calls 1.05x.
- The flag reached the arm: run_code was offered, and the first request is ~600 tokens bigger. GLM-5.3-Flash called it 0 times in 883 tool calls, so code mode cannot cut steps on this model. Cancelled because further tasks cannot change that.
- Step economy must come from the default tools and prompt, not from an extra tool the model ignores.
- Losses on 758 and 792 (duel12g) were checked: hidden-test specifics (exact SQL form; Django class layout), no general cause. One pattern: KaroX's diffs on 792 were 60-177 lines vs OpenCode's 44-64 (bigger changes, more steps).

## 2026-12-02: pool13 built and audited — fresh blind holdout ($0)
- collect_fresh windows (bench repo data/candidates20-22.json):
  - 2026-11-24..12-02: 72 candidates, 43 valid;
  - 2025-10-10..11-10: 72 candidates, 29 valid;
  - 2025-09-10..10-10: 64 candidates, 24 valid.
  - RED/GREEN validation: runs 46836127317, 46841163900, 46841176065.
- Result: 96 tasks, night ids 811-906 (bench commit 80d368a). `pool13_frozen.json` holds the ids.
- Blind audit by two Codex auditors (gpt-6.2-sol + gpt-6.1-sol; cx re-ran 903 and 905 it had skipped): FAIR 45, PARTIAL 24, UNFAIR 26, DISPUTED 1 (`fair_audit/pool13.json`, `fair_pools.json`).
- Rule: the 45 FAIR ids stay blind and are only used to confirm a candidate already chosen on the dev pool (pool12).

## 2026-12-02: rr12g — `--replay-reasoning none` vs default `turn`, free GLM (prereg_rr12g.md): FAIL
- Run 46853301394, wheel dev79, 33 valid of 36 dev tasks.
- Without replay:
  - solves 22 vs 23;
  - wall time geo-mean 1.26x (slower);
  - model calls 1.81x; input 2.6x; model time 11.2 h vs 7.5 h;
  - reasoning tokens 1.3x higher in total, although lower per call.
- Without its earlier thoughts the model re-derives context with many more steps. The early 9-task view (geo 0.87) was noise.
- Replaying reasoning is a real saving: keep `turn` as the default.
- Speed levers ruled out so far:
  - code mode (GLM never calls run_code);
  - dropping the reasoning replay.
- The remaining gap vs OpenCode is behavioural (more test runs, probes and searches); see the duel12g analysis.

## 2026-12-02: strategy review + blind acceptance-oracle audit (prereg_oracle_audit.md) — gate FAIL on pool12
- Multi-agent strategy review: Codex gpt-6.2-sol, Gemini 4 Neon and Devin SWE-2.1, then a hostile Codex critique.
  - All agree: the plateau is architectural. On Haiku the frontier is the ~25% of FAIR tasks no CLI solves.
  - First bet: an executable, patch-blind acceptance oracle.
- Audit ($0): a KaroX dev79 child on GLM writes the suite from the task plus HEAD only; it is graded model-less on archived final diffs.
  - Runs: oracle12 46928267142 (dahl2); oracle11 46935002948 (FreeInference) + 46942516658 (dahl2).
  - Grader: hard12.yml arms=oraclegrade.
- **pool12** (GLM oracle on GLM diffs, the pre-registered gate):
  - coverage 94%, recall 57.1% (CI 34-79), false flags 32.4% (CI 17-48);
  - pooled: fails flagged 35/57, solves flagged 40/120;
  - **FAIL** (required ≤10%; outside the redesign band).
- **pool11** (GLM oracle on Haiku diffs, cross-model):
  - coverage 92%, recall 50.0%, false flags 9.9%; pooled 31/62 and 16/154 (this would pass);
  - frontier: 610, 654 and 677 flagged in 6/6 failed attempts; 627 1/6; missed 615 and 694; 658 has no suite.
- False flags concentrate in a few tasks. There the suite asserts an exact output that the task leaves open (e.g. sqlglot-6573 "if converting to EXTRACT is correct"), so every candidate fails, correct ones included.
- Exploratory, not pre-registered — the oracle as a selector among candidate patches:
  - GLM, pooled over CLIs: pass@1 70.9 → 73.9 (pass@k 85.3);
  - KaroX alone: no gain;
  - Haiku: no headroom.
- Decision: as specified, the oracle is not shipped as a repair trigger. The blind suite does carry the missing dimension for 3 of the 7 recoverable frontier tasks.
