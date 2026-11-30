# Pre-registration: tw74g — dev74 `--test-watch` screen on free GLM (Dahl)

Written 2026-11-30 before the run. In bc73h two trials lost ~1200 s waiting blind on a hung suite piped to
`tail`; the junit1 probe showed the hangs are the suites' own. --test-watch (4d707ab) names the running test
of a silent pytest run and ends a job_output wait early when one test has run 90 s.

**Tasks.** The same 27 dev tasks as bc72g/bc73h (`p2_tasks.json[0:27]`).
**Arms.** karox6 = dev74 `--baseline-check`; karox6b = dev74 `--baseline-check --test-watch`. dahl2 (GLM-5.3-
Flash), 1 attempt, parallel 12, $0.
**Endpoints.** Primary (mechanism): seconds spent in job_output waits that ended without the job finishing,
summed, ratio feature/control <= 0.5, AND solves feature >= control - 1, AND early returns fired >= 1 with the
named test hand-checked as the hung one. Reported, not gated: total test seconds, geo wall, tokens, container
CPU-s / peak memory (cstats), plugin load failures (must be 0), early returns on tests that then finished
within 30 s (false alarms). A GLM screen only decides whether a <= $1 Haiku check is worth it.
