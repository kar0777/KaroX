# Pre-registration: bc72g — dev72 `--baseline-check` screen on free GLM (Dahl)

Written 2026-11-29 before the run. dev72 (391b298) adds a JUnit report so the check also fires when the
model filters pytest output (`| tail`, `grep`): 84 of 218 old stash-baseline runs were of that kind.

**Tasks.** 27 dev tasks `p2_tasks.json[0:27]` (530 ... 633; seen in P2 B1, not in bc71h).
**Arms.** karox6 = dev72 (feature off), karox6b = dev72 + `--baseline-check`. GLM-5.3-Flash via dahl2,
1 attempt, parallel 12. Cost $0.

**Endpoints (same as bc71).** Stash-style baseline seconds ratio feature/control <= 0.5, solves feature >=
control - 1, test-run seconds ratio <= 1.0. Also reported: notes fired, notes in trials whose pytest command
filtered output (the dev72 addition), any note whose classification is wrong (hand-check 5), and any
pytest run that errors on the injected `--junitxml` (must be 0). A GLM screen only decides whether a
<= $1 Haiku check is worth it; it is not evidence for the bar.
