---
name: tesser
description: Run KaroX's checks and tests on a Tesser cloud machine (Linux) instead of this computer. Use for any run bigger than one or two small test files.
---

# KaroX on Tesser

KaroX is a CLI: there is no server to start, only checks to run. `tesser` copies the worktree
(what git does not ignore) to the box before each command. Edit and commit locally.

```bash
tesser make --size large                                        # once per worktree: 4 cores
tesser exec -- bash .agents/skills/tesser/scripts/test.sh       # all of CI's Linux checks
tesser exec -- bash .agents/skills/tesser/scripts/test.sh tests/test_tui.py tests/test_mcp.py
tesser exec -- uv run --no-sync pytest tests/test_tui.py -k undo
tesser usage                                                    # what is left of the credit
tesser rm <box_id>                                              # when the worktree is done
```

- In Git Bash on Windows set `MSYS_NO_PATHCONV=1`, or `/paths` in the command are rewritten.
- The whole run takes longer than most tool time limits: start it in the background.
- Windows and macOS are checked by GitHub only (`.github/workflows/ci.yml`): push for those.
- Never send a model key or the user's own files to a box; no test needs one.
- After a change of `uv.lock`: `tesser exec -- uv sync --locked --python 3.12`.
