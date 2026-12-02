# Pre-registration: rr12g — `--replay-reasoning none` vs default (`turn`), free GLM ($0)

Written 2026-12-02 before the run.

**Why.** In duel12g, 55% of KaroX's model time went to calls longer than 60 s. Those are long generations: about 1.7k output tokens at about 20 tok/s, and 392 of the 434 steps with more than 1000 output tokens are over 60% reasoning. KaroX also sends 12% more input per call than OpenCode.

Under the default `turn` policy, a one-task run replays every earlier reasoning block on every call. Hypothesis: dropping the replay shrinks the input and may shorten the model's re-thinking, with no loss of solves.

This is a mechanism change in the request, not a task rule.

**Tasks.** The dev pool: pool12 FAIR, 36 ids. pool13 stays blind.

**Arms.** Both use wheel dev79 and run side by side in one job per task.
- karox6: shipped default.
- karox6b: `--replay-reasoning none`.

Run settings: upstream dahl2, 1 attempt, parallel 4.

**Primary (dev screen, both must hold).**
1. Agent wall time: the geometric mean per task of b / a is <= 0.90.
2. Solves: b >= a - 1 on valid tasks.

**Reported.**
- model calls;
- input tokens per call;
- reasoning tokens;
- calls longer than 60 s;
- flips.

**Next.** A pass goes to confirmation on the pool13 FAIR holdout (45 tasks, both arms, same rules). It does not become the default before that.
