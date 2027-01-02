# KaroX 6 — decisions

Each entry: what was decided and why. User decisions (from `KAROX6_BUILD_PROMPT.md`)
are marked **[user]** and are not revisited without asking the user.

## Fixed by the user

- **D-001 [user]** Rebuild from scratch in `D:\проекты\KaroX-6`; KaroX 5 is a source of
  lessons only, none of its code is carried over.
- **D-002 [user]** Python 3.12+, `uv`, minimal dependencies, lazy imports.
- **D-003 [user]** Windows, Linux and macOS from the first release (CI matrix on all three).
- **D-004 [user]** One core, many clients: headless CLI (JSON stream), light TUI, MCP server
  (stdio + Streamable HTTP), MCP client. Providers: OpenAI-compatible Chat Completions and
  Responses, Anthropic Messages, Gemini (with `thought_signature` round-trip).
- **D-005 [user]** No ChatGPT-subscription login, no ACP or other editor protocols.
- **D-006 [user]** Minimal safety at start: only explicitly destructive commands need
  confirmation, using a ready-made, permissively licensed rule set. No word bans
  (e.g. "publish").
- **D-007 [user]** Bench = Harbor + `kar0777/karox-hard12-bench`; new adapter
  `harbor_agents/karox6_agent.py`, the KaroX 5 adapter stays untouched. Model
  `deepseek-v4.1-flash-1017` via ReformBoss, one paid run at a time, parallel <= 3.
  Push only to a new branch (`karox6/main`) of `kar0777/KaroX`; never `main`; publishing
  only with explicit permission.

## Engineering decisions

- **D-008** Resource targets enforced in CI by `scripts/perf_check.py`: `karox --version`
  <= 300 ms (median of 7), idle RSS of the headless stack <= 80 MiB.
- **D-009** Distribution and import package are `karox6` (so it can sit next to an installed
  KaroX 5, whose import package is `karox`); console scripts are `karox` and `karox6`.
  Build backend hatchling (pure-Python wheel, no compilers).
- **D-010** Only runtime dependency in core: `httpx`. Tests use plain `pytest` and
  `asyncio.run` (no pytest-asyncio).
- **D-011** Design reference is DeepSeek Harness (MIT) because DeepSeek-V4.1-Flash scores
  well with it and was very likely trained on harnesses of this shape. Tool names and
  argument names follow the de-facto standard shared by DSH, OpenCode and Claude Code
  (`bash`, `read`, `write`, `edit`, `glob`, `grep`, `todo_write`, `job_*`), so models
  meet in-distribution tools. Source study: DSH 0.2.2-rc.1 local package (2026-11-15).
- **D-012** Dangerous-command guard: port of the rules of
  `kenryu42/claude-code-safety-net` (MIT, 2k stars, also shipped as a DSH/OpenCode
  plugin), restricted to the catastrophic subset the user listed (rm -rf of root/home/
  workspace/.git, PowerShell/cmd equivalents, find -delete on .git, dd/mkfs/disk erase/
  writes to block devices, git push --force). One own rule is added because the catalog
  lacks it: SQL `DROP DATABASE`/`DROP SCHEMA` through database CLIs. Codex CLI's rule set
  (Apache-2.0) was considered and rejected: on POSIX it flags every forced `rm`
  (`rm -rf build`), which would block normal autonomous work. Not blocked at start (a user
  decision if wanted later): `git reset --hard`, `git clean -fd`, `git checkout -- path`.
- **D-013** Every run end copies the changed files to `<session>/submissions/NN/` (files +
  `manifest.json` with sha256, `null` = deleted; 5 MiB per file, 50 MiB per snapshot). It is
  for grading a finish later (bench `snapverify`) and never feeds back into the run;
  `--no-snapshot` turns it off. KaroX's own home is never reported as a changed file.

## Evaluation hygiene

- **D-020** Judge only on held-out tasks. Night tasks are `data/night_tasks.txt` lines 13-73
  of the bench repo. Burned (analysed before KaroX 6, never used for scoring):
  **13, 28, 32, 39, 40, 46, 52, 57, 59, 68, 71**. Every task whose trajectory is analysed
  to change KaroX 6 gets added here and leaves the scoring pool. Added 2026-11-22: **21,
  35, 48, 60, 65** (h12 tasks of the bench's `disc` set, read for the dev38 prompt) and
  **47, 54, 58, 62, 70, 73** (read for time sinks after or1, 2026-11-16).
- **D-021** No rule may mention a specific task, repository or library. Every prompt/tool
  change goes through an A/B on the same tasks; a rule without measurable gain is removed.
- **D-022** Rival baseline (already paid): run `43027228648`, night tasks 13-73,
  OpenCode 24/61, DSH 24/61, KaroX 5 17/61 (Synthetic upstream, same model).
- **D-023** Development pool (trajectory analysis, A/B of changes): night tasks 1-12 plus the
  burned tasks of D-020. Held-out runs (13-73 minus burned) are for judging only; reading a
  held-out failure trajectory to change KaroX burns that task (add it to D-020).
- **D-024** KaroX 6 bench runs run only the `karox6` arm. The score is computed by one local
  report over the union of the new KaroX 6 trials and the baseline trials of D-022, because
  the report's environment-failure rule (a P2P test failing in every trial of a task) must
  see all arms.
- **D-025** [user, 2026-11-15] Bench runs use the Synthetic upstream (`upstream=synthetic`,
  same model DeepSeek-V4.1-Flash-1017 and the same enforced sampling profile; also the
  upstream of the D-022 baseline). ReformBoss was too slow: it refuses a key seen from more
  than 3 client IPs in 10 minutes, and parallel GitHub runners keep tripping it. The first
  held-out run on ReformBoss (43723372988) was cancelled before any task finished.
- **D-026** [user, 2026-11-15] Free fast dev lane: GLM-5.3-Flash on FreeInference (Harvard
  SEAS; free, $80/day quota, 2 concurrent requests per key, prompts logged for research),
  bench `upstream=freeinference`. A different model from D-022: A/B tests and development
  runs may use it, with every rival re-run on GLM for comparison (never scored against the
  DSV4.1-Flash-1017 baseline). The M2 verdict stays on DeepSeek-V4.1-Flash-1017.
- **D-027** [agent, 2026-11-15] TUI = inline chat on prompt_toolkit alone (extra `tui`,
  imported only by `karox chat`), own ANSI rendering; plain `input()` when the extra is
  missing or stdin is piped. Measured on top of the headless stack (warm import / added
  RSS): prompt_toolkit 170 ms / +6 MB; prompt_toolkit + rich 320 ms / +12 MB; Textual
  350 ms / +13 MB. Textual's full-screen mode also takes the terminal scrollback away; rich
  adds nothing the chat needs.
- **D-028** [agent, 2026-11-15] E1 adopted into BASE_PROMPT ("work economically ... fewer,
  fuller steps" and "do not hunt for a ready-made fix in package caches, other installed
  copies or unreachable git objects"): on the 8 dev tasks both arms ran, 7/8 vs 5/8 solved
  with 10% fewer LLM calls and 18% fewer input tokens. H1 (fix the cause everywhere)
  rejected: no score gain, +31% calls on its first 4 tasks.
- **D-029** [user, 2026-12-25] Check the provider before KaroX. No conclusion "KaroX is worse", no feature built on such a
  result and no long run until it is shown for that lane that the model gets everything KaroX sends: its own thinking
  (bench `desktop/lane_check.py`, share near 1.0), tool results, pictures, effort and output limit. A 200 answer proves
  nothing, servers drop unknown fields silently. Reason: on FreeInference KaroX forgot its plan at every step (fixed in
  dev39), and dev29 to dev37 were tuned on such runs. If the lane is at fault: repair the connection, measure again, then judge.
- **D-030** [agent, 2026-12-25; confirmed 2026-12-26] `final_check` is on in the CLI. Whole test suites were half of KaroX's time on
  the Haiku duels; the GLM A/B halved the time at level solves. Confirmed on Haiku against Claude Code (bench `duel48h`, 66 pairs):
  time 0.55 [0.41, 0.72], solves 46 against 43. The default stays.
- **D-031** [agent, 2026-12-27] `final_check` does NOT end the related tests early. The case for it: half of KaroX's wall time in the `duel48h` pairs was
  `final_check` (3479 of 7127 s), 9 of 135 recorded checks went past 120 s with 54% of the time of all, and none found anything after 99 s. Tried with the
  nearest test files first, on 22 recorded changes with planted breaks the new tests do not see (bench `verify13`, bars written before: 95% of all breaks
  found, 90% where the check ended early). 120 s: 0.34 of the time, but 70 of 75 breaks (93%) and 42 of 47 (89%). 240 s: the four breaks of mempalace-3087
  were missed again, 90% was out of reach. The first try (`verify12`) had failed as well. Code: branch `early-end`. Kept from it: a killed run reports what ran, and a
  test that hangs because of the change fails the check. Open idea: answer after two minutes and let the rest run on, in a chat only.
- **D-032** [agent, 2026-12-29] Ideas of others that KaroX does not take, with the evidence.
  * A reminder to go through the requirements again after a passing check (TransHarness, arXiv 2611.33757; +1.1 to +7.9 points, the published intervals include zero). The same family failed here
    in every form: the audit sentence (4 against 8 solved), a fresh reviewer (1 of 12 faults named, gaps "found" in 15 of 18 good solutions), the check against the issue (2 of 40 failures), and tonight
    the question "which decisions would you have asked about?" at the end of 40 recorded Haiku runs (the real fault in 3 of 20; 6 of 20 solved ones would have been changed).
  * A bare prompt with a shell for everybody (Freehand, arXiv 2612.02442): better on the strongest models, 5 to 7 points worse on Sonnet, GPT-6 Sol and DeepSeek Flash.
  * Commands of one step side by side: 3 of 856 steps on GLM and 6 of 1009 on Haiku hold more than one command.
  * A pointer to the full log in the checkpoint: the checkpoint is 0.3 of 10 points behind the full history, there is nothing to win.
- **D-033** [agent, 2027-01-01, on the user's order to take the project to a new level] KaroX is to be the agent that works best with a model on one's own computer. Why: a small
  first request (2,892 tokens against 7,149 to 12,069 of OpenCode, Qwen Code, Codex and Claude Code; pi 1,314) and little memory count most there, and nobody else took care of the window.
  * Ollama is spoken to in its own protocol (`providers/ollama.py`): `/v1` puts the window back to the default (4,096 below 24 GB of graphics memory) with every request, and ignores `num_ctx`.
    32,768 is asked for, less only when `/api/ps` shows that this brings the whole model onto the card.
  * Read-ahead (`chat_ahead.py`), only for local servers, where it costs nothing. Hybrid models (Qwen 3.5) keep their state at two points, 4 and 1,028 tokens before the end of a prompt. So
    the first request ends without a user message, later ones with a filler of 1,000 tokens. A "." as the message lost a third of the cache.
  * The benchmark against six other agents is preregistered in the bench repository (`data/prereg/local1.md`, `local2.md`).
- **D-034** [user, 2027-01-01: "1 and 2 I like, 3 as a mode to choose"] Three ways to be faster and cheaper, each with its measured ceiling (duel48h: 66 Haiku runs, s56: 37 Sonnet runs).
  * Answer early, check on (`tools/finalcheck/later.py`, `chat_checks.py`), in the full-screen chat only. Early answers only when everything so far is good: that holds for 1,024 s of the 2,333 s
    recorded checks spent past 45 s (of 8,137 s in all; less with today's limit of 180 s). A failure so far, a new test that does not show the change, or no second run side by side: it waits.
    The result counts only while the Python code is the one that was checked. One repair turn, which waits for its own check, so there is no chain.
    The first live trial (GLM, 4 chats) never answered early: the model names all of `tests`, and the new test came after the slow files. The new tests now run first.
    The second (first answer after 50 to 73 s instead of 105 to 233) lost a real failure: the model touched up a docstring after the early result, and the result was thrown away. Now the check is
    run again on the changed code, without a request to the model. And the models wrote "final_check passed" in 4 of 4 answers, so KaroX itself says that tests still run.
  * Less thinking on simple steps: steps without an edit (reading, tests, last answer) write 11 % of the Sonnet price and 19 % of the Haiku price. Half of that is the most there is to win, 5 to 10 %;
    and `ease1` took longer at low effort. The edits (43 % and 22 %) are where quality is made. Not built for that gain alone.
  * A strong and a cheap model together (working name "fint"): the two-agent form (the strong one plans and reviews, the cheap one works in a lasting conversation of its own). Handing over only reading and
    tests reaches at most 35 % of the Sonnet price before the cost of the hand-over; the rest sits in the edits (62 %). So the cheap model has to write the code, and quality decides.
- **D-035** [agent, 2027-01-02, on the user's order of 2027-01-01] fint is built as an optional mode, off by default: one review request with the code packed by the harness (`core/reviewpack.py`, `core/review.py`),
  one repair round by the cheap model. Evidence (bench `data/prereg/fint1.md` to `fint3.md`, 30 to 40 recorded Haiku changes, repairs by GLM-5.3-Flash): without findings 0 of 10 repaired; a reviewer that walks through
  the project 6 of 10 and none of 9 broken, but as dear as the strong model alone; one doubt from the patch alone 5 of 19 and 1 of 20 broken (open); the packed code 4 of 12 and 0 of 18 broken (GO). Not recommended to users as better than a
  strong model alone until a real pair has been measured. Not taken: handing the work over in the middle, a reviewer with tools, more than one round.
  Later on 2027-01-02: fint4 (56 fresh patches) did not confirm it: 5 of 28 repaired, 1 of 28 broken. It stays as an experiment, off, and is not recommended until a live pair beats the strong model alone.
