# Pre-registration: tw78h — dev78 test watch on/off, Haiku 5.5 (<= $1)

Written 2026-12-01 before the run, with the user's go ("сначала разбери повторы с советом, потом прогон на хайку").
Follows tw77g (GLM: test seconds 0.46x, solves 6 = 6, rerun count criterion failed; the rerun consult found
the counter flawed and the extra reruns cheap, see PROGRESS) and dev78 (every failure in a file, a block per run).

**Tasks.** 24 more pool12 tasks (not in tw77g), `random.Random(7878).sample(pool12 minus tw77g, 24)`:
717,719,721,722,723,724,727,729,747,749,750,752,760,761,764,765,769,781,789,791,795,799,801,807.
They stop being blind for a bar run.

**Arms.** Same wheel dev78. karox6 = `--baseline-check`; karox6b = `--baseline-check --test-watch`.
anthropic lane (claude-haiku-5-5), 1 attempt, parallel 10. Budget ~$0.8, cap $1 (both arms).

**Primary (all three).**
1. Test-run seconds watch <= 0.90 x no watch.
2. Solves watch >= no watch - 1.
3. Seconds spent in same-target reruns without an edit (eval_tw76 v2 counter): watch <= no watch.

**Hand-checked, must be 0:** a false block statement. Before evaluating: grep both arms for usage-limit 429s.
**Reported:** cost per arm, rerun counts, blocks, early returns, geo wall, tokens, CPU / peak memory.
A pass is still not the bar (the bar needs an audited fresh pool vs CC and OpenCode).
