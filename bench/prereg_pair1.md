# Pre-registration: pair1 — can a same-model judge pick the solving patch of two?

Written 2026-11-29 before any judge call (bench/audit26.md, lever P1).

**Question.** Best-of-2 is worth building into KaroX only if Haiku 5.5, given the task statement and two
final diffs, picks the one that passes the hidden tests clearly more often than chance. The selection only
matters where the two attempts disagree, so the probe uses exactly those cases.

**Cases.** pool10-late + pool11 FAIR tasks where stored trials disagree (one reward 1, one reward 0):
19 tasks. Per task one passing and one failing `verifier/agent.diff`, both from KaroX when KaroX's own
attempts disagree (11 tasks), otherwise from any arm (KaroX, Claude Code, OpenCode). Deterministic choice:
first passing and first failing trial with a non-empty diff, by sorted path (an empty patch is never a real choice). The judge sees only `instruction.md` and the two
diffs (each cut at 60 000 chars); arm names, rewards and tests are never sent. Answer key kept outside the
bench repo.

**Judge.** claude-haiku-5.5, Anthropic API, default sampling, max_tokens 8000, answer = exact last line `ANSWER: A|B` of an end_turn reply, no tools, prompt fixed in
`probes/pair1/prompt.json` (written now, never edited after results). 4 calls per task: each diff is shown as A
twice and as B twice (p.diff is A in samples 0 and 2; which file passes is a hash coin, 10 of 19 p). Verdict per task = majority of parsed answers (2-2 = tie = miss).

**Rule.** GO (build best-of-2 and A/B it on a fresh pool) iff the judge picks the passing diff on
>= 14 of 19 tasks (chance 9.5; binomial one-sided p ~ 0.03) AND on >= 8 of the 11 KaroX-vs-KaroX tasks.
Otherwise best-of-2 by a judge is dropped. Position bias reported (share of "A" answers), not a gate.
Transport failures: a call that was sent and failed is not repeated; a task with < 3 parsed answers is
reported and counted as a miss.

**Budget.** 76 calls, ~25k input tokens each: ~$0.25, cap $1.
