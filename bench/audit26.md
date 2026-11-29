# Audit 26 (2026-11-29): why KaroX is not clearly ahead — and the pass bar

No new runs. Inputs: pool10-late + pool11 trials (218 KaroX dev68/dev70, 162 Claude Code, OpenCode),
Haiku 5.5, same tasks; KaroX source at 576dbd4. Helpers (read-only): 4 x Devin SWE-2.1 Max
(trace pairs 530-586, 588-688; loop/context; tools), agy Gemini 4 Neon (prompt diff), Codex gpt-6.2-sol
(root causes + bar). Every helper claim below was checked against code or counted over all trials
(scripts in the session tmp: telemetry26, edits26, explore26, wall26, baseline26, passk, jobwait).

## What the numbers say (all trials, not the 8 sampled pairs)

| 67 FAIR tasks, 2+ attempts | pass@1 | solved by some attempt |
|---|---|---|
| KaroX | 68% | 76% |
| Claude Code | 66% | 73% |
| OpenCode (39 tasks) | 72% | 74% |

- Solves: a tie within noise. Over 81 shared tasks CC solves more on 8, KaroX on 11.
- Cost: KaroX 0.57x CC (fewer calls: 0.72x per trial; NOT less reading — KaroX sees 1.13x more tool
  output before its first edit).
- Wall: KaroX 398 s vs CC 375 s per trial. Model+harness time 61 s vs 133 s (KaroX is faster), test
  runs 286 s vs 157 s (+129 s). The gap is long test runs: runs >= 120 s add 173 s/trial vs 87 s;
  stash-and-rerun baseline comparisons occur in 56% of KaroX trials vs 37% (45 s vs 15 s per trial).
  Test runs per trial, parallel-flag share and targeted-test share are the same in both arms.

## Fundamental cause of "going in circles"

1. Same model, same kind of loop: all three CLIs converge to the same ceiling. Harness prompt/tool
   edits move solves by +-2-5 pp; our A/B rounds use 20-45 tasks (95% CI about +-15 pp), so wins and
   losses were mostly noise. The earlier issue audit (2026-11-24) adds: ~60% of remaining failures
   need specifics not derivable from the issue; the reachable rest are sibling paths / boundaries.
2. KaroX already wins on cost and model time; it loses wall time only on verification breadth, and
   cutting verification (V1) cost -8.9 pp. Speed has to come from cheaper verification, not less.
3. A harness edit can only produce a large jump by adding compute or information the rivals do not
   use. Reviewer-on-one-patch (2026-11-2x) and pointer notices were tried and dropped.

## Helper claims checked

Confirmed and fixed: `job_output` wait returned "running" in 0 s when the shell had exited but a child
still wrote (5/218 trials, 4 followed by a long `sleep`) — commit e717263, test fails without it.

Confirmed in code, no measurable effect in the bench: harness notices are plain user messages (1
notice in 218 trials); job-finished notes are appended to the last tool result; KaroX edits through
shell heredocs (633 shell vs 46 tool edits; solve rate does not differ by edit mode); exit marker is
the shell's (same semantics as Claude Code's Bash; `pipefail` would break `| head`).

Refuted by counts: "KaroX stops at the visible example / defers scope" (deferral language in the
final answer: KaroX 31% of trials, CC 38%; KaroX solve 61% with it, 60% without); "KaroX explores less"
(more output read before the first edit).

## Pass bar (pre-registered; "clearly the best CLI" on one model)

Fresh pool (never analysed), FAIR tasks only (both auditors), >= 80 tasks, 2 attempts per arm, same
model and lane for all arms, KaroX vs Claude Code and vs OpenCode, each separately:
- solves: KaroX pass@1 - rival >= +5 pp AND paired-bootstrap 95% lower bound > 0 (tasks, 10 000, seed 1);
- cost per solve <= 0.80x the rival;
- wall: geometric per-task ratio <= 1.00 with 95% upper bound <= 1.10.
All three hold against both rivals -> bar met. Today's standing (pool11): solves +-0, cost/solve 0.86x
CC / 0.98x OC, wall 1.10x CC / 1.24x OC -> not met (solves margin and wall).

## Next levers (each with a $0 or cheap gate before any agent run)

- P1 pairwise patch selection (new compute lever, uses the cost headroom): two KaroX attempts, a
  same-model judge picks one given the issue and both diffs. Headroom: 11 KaroX-discordant FAIR tasks
  (+8 pp if perfect). Gate: offline on stored diffs of the 19 any-arm discordant tasks, 3 samples.
- P2 cheaper verification (wall): baseline comparisons re-run only the failing test ids on the
  original code, not the whole suite; long suites started in the background while work continues.
  Gate: offline counterfactual on traces (time saved, and whether any solved trial needed the
  whole-suite baseline to find its bug).
