# KaroX 6 benchmark notes

This page records the benchmark behind the numbers in the [README](../README.md) for the 6.0.0b1 beta. These are **early results** from a small evaluation, not a broad leaderboard claim.

## Method

Benchmark run: December 2026.

- **Tasks:** 15 real, recent GitHub issues from public Python repositories. The task list is [`speed15`](https://github.com/kar0777/karox-hard12-bench/blob/devin/bench/data/sets/speed15.txt) in the public benchmark harness.
- **Isolation:** each task runs in its own Docker container.
- **Grading:** the task's own hidden tests, run through Harbor.
- **Attempts:** one attempt per task per CLI.
- **Model control:** all CLIs in a comparison use the same model through the same gateway with the same sampling settings.
- **Cost:** model list price. For GLM-5.3-Flash the prices used are $0.15 / 1M input tokens, $0.03 / 1M cached input tokens and $0.50 / 1M output tokens.
- **Harness:** [karox-hard12-bench](https://github.com/kar0777/karox-hard12-bench/tree/devin/bench), branch `devin/bench`.

## Larger run: 60 tasks × 3 attempts (December 2026)

Set `night60` in the harness (`data/sets/night60.txt`, with a per-task evidence table in `night60.md`): 40 recent GitHub feature/bug tasks (Rust, Go, TypeScript, Python) and 20 Terminal-Bench-style tasks (ops, ML, CAD, data). Tasks were picked by a helper agent before the run for diversity and fairness (tests must check only what the instruction states; tasks with broken verifiers or never solved by anyone were excluded), never by which CLI wins. Three independent attempts per task per CLI, 60-minute limit per attempt, Harbor sandbox, hidden tests. All three CLIs used the same free model (`stealth/tinsel-alpha` on OpenRouter, an anonymous model offered for free during its stealth period) through the same LiteLLM gateway and sampling profile. Versions: KaroX 6.0.0.dev79, Claude Code 2.1.337, OpenCode 2.4.4. Harness run 47571184651.

| CLI | solved | GitHub tasks (120 attempts) | Terminal-Bench-style (60 attempts) | agent time (sum) | model calls | input tokens | output tokens |
|---|---:|---:|---:|---:|---:|---:|---:|
| KaroX 6 | 84/180 | 66 | 18 | 5,704 min | 57,855 | 4.76B | 20.0M |
| OpenCode | 67/180 | 46 | 21 | 7,054 min | 51,711 | 3.60B | 17.6M |
| Claude Code | 65/180 | 43 | 22 | 8,007 min | 48,990 | 3.50B | 20.7M |

Tasks with at least one solved attempt: KaroX 37/60, OpenCode 36/60, Claude Code 33/60 (GitHub tasks: 29, 23, 22 of 40). Tasks where one CLI alone had the most solved attempts: KaroX 16, OpenCode 10, Claude Code 6.

Resources per attempt (the task's main container, which includes the project's own tests and builds the agent ran):

| CLI | peak memory median | mean | p90 | CPU time median | mean |
|---|---:|---:|---:|---:|---:|
| KaroX 6 | 542 MB | 1,060 MB | 3,113 MB | 96 s | 253 s |
| Claude Code | 1,279 MB | 1,738 MB | 2,763 MB | 67 s | 214 s |
| OpenCode | 2,585 MB | 2,958 MB | 4,038 MB | 81 s | 253 s |

Caveats: one model only, and it is a temporary stealth model, so absolute numbers will not carry over to other models. The provider did not cache prompts, so the input-token column is a volume, not a cost. Claude Code saw 180 HTTP 429 responses through the gateway (KaroX 0, OpenCode 0); 2 KaroX and 3 OpenCode attempts ended with a rate-limit exception. KaroX is behind on the Terminal-Bench-style slice, where it often stopped well before the time limit while the others kept working. Because of Claude Code's 429s this run is not counted in the README leaderboard, and it is a single run: on this set KaroX builds scored between 68 and 91 of 180 across runs, and in two later four-CLI runs Claude Code solved 90 vs KaroX 73, then KaroX 91 (of 177) vs Claude Code 86. Read the headline gap as one favourable run, not a lead. The same holds for both slices: across seven complete runs on this set, KaroX / Claude Code / OpenCode solved 443 / 420 / 400 of 840 GitHub-task attempts (377 / 377 / 354 without this run) and 136 / 131 / 120 of about 420 Terminal-Bench-style attempts, so the early stopping seen here is not a stable deficit.

## GLM-5.3-Flash

> **Correction, 13 December 2026: the Claude Code row below is not a fair comparison.** Our benchmark gateway translates Claude Code's protocol for this model, and that translation dropped the model's reasoning. KaroX and OpenCode speak the model's own protocol and kept it. With long histories, GLM reasoned in 2-21% of Claude Code's calls (depending on the provider) against 54-69% for KaroX and OpenCode. This probably cost Claude Code solves, extra calls and money, so do not use this table to compare it with the others. The gateway is fixed ([test](https://github.com/kar0777/karox-hard12-bench/blob/devin/bench/gateway/tests/test_reasoning_replay.py)); Claude Code has not been re-measured yet. The KaroX and OpenCode rows are not affected. In the logs we checked from the 60-task run above, the model returned no reasoning to any CLI, so there was nothing to lose there.

Tested versions: KaroX 6.0.0.dev79, Claude Code 2.1.329, OpenCode 2.3.2.

| CLI | solved | agent time (sum) | model calls | input tokens | cost | cost/task |
|---|---:|---:|---:|---:|---:|---:|
| KaroX 6 | 9/15 | 276 min | 1,206 | 96M | $3.88 | $0.26 |
| Claude Code | 9/15 | 450 min | 4,887 | 501M | $16.67 | $1.11 |
| OpenCode | 8/15 | 286 min | 1,492 | 94M | $3.61 | $0.24 |

KaroX and OpenCode are close on solves, time and cost in this run.

## Claude Code, 66 tasks on Claude Haiku 5.5

66 recent GitHub issues from public Python repositories, drawn before the run from tasks whose hidden tests check only what the issue states. One attempt per task per CLI, Claude Haiku 5.5 on Anthropic's own API, both CLIs side by side on the same machine. KaroX 6.0.0b8.dev48, a development build of 6.0.0b8; Claude Code 2.1.353. The plan was written before the run: [duel48h.md](https://github.com/kar0777/karox-hard12-bench/blob/devin/bench/data/prereg/duel48h.md). Harness runs 51913254406 and 51927263656.

| | KaroX 6 | Claude Code | KaroX / Claude Code per task (95% CI) |
|---|---:|---:|---:|
| solved | 46/66 | 43/66 | difference +3 tasks (-2 to +8) |
| agent time, sum | 139 min | 390 min | 0.55x (0.41 to 0.72) |
| agent time, median task | 56 s | 109 s | |
| list price, sum | $1.30 | $1.04 | 0.83x (0.73 to 0.96) |
| CPU time, sum (57 tasks) | 89 min | 347 min | 0.42x |
| peak memory, mean (57 tasks) | 503 MB | 1,537 MB | 0.30x |

KaroX alone solved 5 tasks, Claude Code alone 2, both 41, neither 18: a tie on solves. Without the three longest Claude Code attempts the time ratio is 0.62 (0.48 to 0.79). On the 36 tasks that took Claude Code two minutes or less both were equally fast (0.94, 0.78 to 1.13); the lead comes from long tasks, where Claude Code often waited for commands it had moved to the background.

The typical task was cheaper with KaroX, the sum was not: one KaroX conversation went far over 100,000 tokens, where this model costs five times as much. 6.0.0b8 shortens conversations before that point; that was checked on the recorded sessions only, not in a new run.

A blind review of the 41 pairs that both solved (Gemini Neon, labels shuffled) gave KaroX +0.61 points of 10 (+0.05 to +1.17). All of it came from added tests: KaroX added some in 41 of 41 patches, Claude Code in 24.

Caveats: one model, one attempt per task, Python only, and the makers of KaroX ran it.

## Codex CLI, 36 tasks

36 recent GitHub issues from public Python repositories, chosen before the run from tasks whose hidden tests check only what the issue states. One attempt per task per CLI, GLM-5.3-Flash on FreeInference, the same gateway and sampling settings. KaroX 6.0.0b7, Codex CLI 0.174.0. The plan was written before the run: [codex12.md](https://github.com/kar0777/karox-hard12-bench/blob/devin/bench/data/prereg/codex12.md). Harness runs: KaroX 49013585062, Codex 49184066437.

| | KaroX 6 | Codex CLI | KaroX / Codex per task (95% CI) |
|---|---:|---:|---:|
| solved | 29/36 | 26/36 | difference +3 tasks (-1 to +7) |
| agent time, sum | 447 min | 92 min | 4.0x (3.3 to 5.0) |
| model calls | 2,698 | 1,486 | 1.9x (1.7 to 2.3) |
| output tokens | 1.81M | 0.44M | 3.8x (3.2 to 4.5) |
| cost at list price | $7.31 | $2.75 | 2.8x (2.3 to 3.6) |
| peak memory, median (35 tasks) | 383 MB | 1,242 MB | 0.32x |
| CPU time, median (35 tasks) | 135 s | 44 s | 4.9x on the sum |

KaroX alone solved 4 tasks, Codex alone 1, both 25, neither 6. The interval of the difference includes 0, so this is a tie on solves. Codex used far less time, tokens and CPU for it. Ratios are geometric means over tasks, with a bootstrap over tasks (10,000 resamples); CPU is the exception.

**Why Codex ran twice.** In the first run (49013585062) our gateway lost the model's reasoning between Codex's calls, and the model nearly stopped thinking: 3% of calls with a long history contained reasoning. That run also ended early, on the provider's daily quota. Codex had 13 of 26 tasks against 19 for KaroX. We judged that result unfair to Codex, fixed the gateway, and wrote down the fix and the plan before running Codex again on all 36 tasks. In the new run every stored piece of reasoning was sent back, and about 90% of calls contained reasoning. KaroX was not re-run because its requests did not pass through the faulty code.

Caveats: one model, one attempt per task, Python only. The two CLIs ran on different machines at different hours, so the time ratio includes some provider and runner noise. GLM is not the model Codex is built for.

## DeepSeek-V4.1-Flash

14 valid tasks; one task was void because the provider rejected both CLIs' first request.

| CLI | solved | agent time | model calls | input tokens |
|---|---:|---:|---:|---:|
| KaroX 6 | 9 | 308 min | 766 | 56M |
| OpenCode | 7 | 329 min | 878 | 62M |

## A small model on an ordinary computer, seven agents

Run of 2027-01-01, [plan written before the run, results and raw rules](https://github.com/kar0777/karox-hard12-bench/blob/devin/bench/data/prereg/local1.md).

The same `qwen3.5:4b` from the same Ollama, no graphics card (4 virtual processors, 16 GB), 20 exercises of Exercism's Python track drawn at random, one attempt each, limit 30 minutes, the model unloaded before every trial. Ollama's window was set to 65,536 for everybody, as its documentation asks for coding agents.

| agent | solved | median time | mean time (limit counted as 1,800 s) | own memory, peak |
|---|---:|---:|---:|---:|
| KaroX 6.0.0b13.dev1 | 17 of 20 | 514 s | 784 s | 35 MB |
| Codex 0.180.0 | 16 | 453 s | 774 s | 202 MB |
| OpenCode 1.19.6 | 16 | 553 s | 779 s | 1,308 MB |
| Claude Code 2.1.358 | 16 | 917 s | 1,094 s | 212 MB |
| pi 1.12.0 | 15 | 283 s | 794 s | 243 MB |
| Qwen Code 0.35.1 | 15 | 747 s | 970 s | 1,104 MB |
| Aider 0.86.2 | 14 | 333 s | 585 s | 288 MB |

**In what they solve, the agents are level:** every difference here is within chance (p = 0.25 to 1.0). pi and Aider are faster in the typical trial. KaroX needs by far the least memory. The exercises are small and probably known to the model; with a graphics card the times are quite different.

A [second run](https://github.com/kar0777/karox-hard12-bench/blob/devin/bench/data/prereg/local3.md) of the same exercises with a later KaroX (6.0.0b13.dev10) and pi: 15 and 16 of 20 solved, and pi took 1 / 2.2 of KaroX's time. Every trial begins with an unloaded model, so a long first request counts fully here; while the model stays loaded, most of KaroX's instructions come from Ollama's cache.

### Ollama as it is installed

The same agents and the first ten of these exercises, with no setting changed ([plan and result](https://github.com/kar0777/karox-hard12-bench/blob/devin/bench/data/prereg/local2.md)). Ollama then gives the model a window of 4,096 tokens on computers with less than 24 GB of graphics memory. Agents other than KaroX and Aider were started with Ollama's own `ollama launch`.

| agent | solved of 10 | window it worked with |
|---|---:|---:|
| KaroX 6.0.0b13.dev9 | 10 | 32,768 |
| Aider | 6 | 8,634 to 12,839 |
| Claude Code, Codex, OpenCode, pi, Qwen Code | 0 each | 4,096 |

Four of the five send a first request that is longer than the window, and Ollama refuses it. pi's fits, but it then asks for an answer of one token and ends. KaroX asks Ollama for the window itself. **This is no comparison on equal terms:** after `OLLAMA_CONTEXT_LENGTH=65536` the agents are level, as the table above shows. KaroX's repairs between the two runs used logs of these exercises.

The tokens of the first request (README) were counted with `o200k_base` on what each agent really sent for the same one-line task: instructions and tool definitions together ([script](https://github.com/kar0777/karox-hard12-bench/blob/devin/bench/local/first/first.sh)).

### A 30B model, for a check

KaroX 6.0.0b13.dev14 alone with Muse Glimmer 1.5 30B (unsloth UD-IQ2_XXS, 10.7 GB) in llama.cpp, the same ten exercises, four processor cores, no graphics card: 10 of 10, median 589 s ([plan and result](https://github.com/kar0777/karox-hard12-bench/blob/devin/bench/data/prereg/glimmer10.md)). One attempt on easy exercises and no other agent beside it: it shows that the two work together, nothing more.

## Blind review of solved patches

These are patches from the GLM-5.3-Flash run above, so the same correction applies to the Claude Code row: its model had lost its reasoning.

The review covered 8 tasks solved by two or more CLIs. Patch labels were shuffled. Two independent reviewer models — Codex gpt-6.2-sol and Gemini 4 Neon — scored the patches from 1 to 10; the table shows averaged scores.

| CLI | root cause | minimal scope | code quality | tests | would merge | ranked 1st |
|---|---:|---:|---:|---:|---:|---:|
| KaroX 6 | 8.1 | 8.7 | 7.8 | 8.6 | 7.3 | 8 of 16 |
| OpenCode | 8.5 | 8.1 | 7.5 | 8.1 | 7.5 | 7 of 14 |
| Claude Code | 6.4 | 6.0 | 5.4 | 4.8 | 3.9 | 1 of 14 |

Median size of a solved source patch: KaroX 26 lines, OpenCode 34, Claude Code 47.

## Caveats

- **Early results:** the primary task set contains 15 tasks and each CLI had one attempt per task.
- The DeepSeek comparison has 14 valid tasks for the reason stated above.
- The results describe the tested models, CLI versions, task set and harness settings; they are not a claim about every model, repository or workload.
- Larger runs across Rust, Go, TypeScript, Python and ML are in progress; no numbers are published for them yet.
- Rival CLI names appear here only as plain-text comparison labels.

## Reproduce with the benchmark harness

The task-running harness is public. Running it yourself requires Docker-backed GitHub Actions runners and a provider key for the model lane you choose; keep keys in Actions secrets, never in the repository.

1. Fork or copy [karox-hard12-bench](https://github.com/kar0777/karox-hard12-bench) with GitHub Actions enabled, and check out branch `devin/bench`:

   ```bash
   git clone https://github.com/kar0777/karox-hard12-bench.git
   cd karox-hard12-bench
   git checkout devin/bench
   ```

2. Inspect the task list in [`data/sets/speed15.txt`](https://github.com/kar0777/karox-hard12-bench/blob/devin/bench/data/sets/speed15.txt) and the workflow in [`.github/workflows/hard12.yml`](https://github.com/kar0777/karox-hard12-bench/blob/devin/bench/.github/workflows/hard12.yml).

3. Configure the Actions secret required by the provider lane you will use. The workflow exposes several lanes; choose one that serves the model under test through the same gateway profile for every arm.

4. Run the **hard12** workflow manually. For the GLM comparison, the relevant inputs are:

   | input | value |
   |---|---|
   | `taskset` | `speed15` |
   | `attempts` | `1` |
   | `arms` | `karox6+opencode_v2+claude_code` |
   | `chunk` | `1` |
   | `upstream` | a configured lane serving GLM-5.3-Flash |

   The `+` form runs the arms side by side in one job. For the smaller DeepSeek comparison, use `karox6+opencode_v2` and a configured lane serving DeepSeek-V4.1-Flash.

5. When the matrix finishes, the `report` job merges the trial artifacts and writes `RUN_REPORT.md` / `RUN_REPORT.json`; it also writes `TIME_BREAKDOWN.md`. Read `RUN_REPORT.md` for solve, time, token and cost aggregates. The additional `HARD12_RESULTS` report is produced for the harness's default task list, not for a custom `taskset` such as `speed15`.

The blind-review table is a separate analysis of already solved patches, using the label-shuffling and averaged-review procedure described above; it is not the output of the task runner's verifier.

## Machine resources

**Machine resources** (same runs; median per task of the task container's peak memory and CPU time, which include the project's own tests the agent ran):

| CLI | peak memory | CPU time |
|---|---:|---:|
| KaroX 6 | 387 MB | 112 s |
| Claude Code | 1,602 MB | 542 s |
| OpenCode | 2,466 MB | 203 s |

The KaroX process itself idles at about 50-70 MB.
