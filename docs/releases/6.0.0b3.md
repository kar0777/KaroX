# KaroX 6.0.0b3 beta

Third beta of KaroX 6: one-line install and uninstall, a guided `/bridge` for ChatGPT and Claude, and sturdier tool calls.

## Install

Nothing has to be installed first. The script gets uv, and uv gets Python 3.12+, when they are missing.

**Windows** (PowerShell):

```powershell
irm https://raw.githubusercontent.com/kar0777/KaroX/main/install.ps1 | iex
```

**macOS / Linux:**

```bash
curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/install.sh | sh
```

Then type `karox` in your project folder. The first start asks for a provider, a model and its API key.

## What's new since 6.0.0b2

- **One command in, one command out.** The same install line updates KaroX. `karox uninstall` removes the program, older venv installs and the data folder. It lists everything, stops a running KaroX, and asks once.
- **`/bridge` sets up Tailscale for you.** If it is missing, the chat offers to install it (winget on Windows, Homebrew on macOS) and to sign in. Then it shows the connector URL and the steps for ChatGPT and Claude. The bridge uses about 40 MB of memory and ~0.2% of a core; the tool list costs about 2.5k tokens per conversation in ChatGPT or Claude (details in `docs/chatgpt.md`).
- **Sturdier with open-weight hosts.** Tool calls a server leaves in the reply text (DeepSeek DSML or tool tokens, `<tool_call>` tags) become real calls instead of ending the run.
- **Leaner tool output.** `todo_write` answers in one line, and shell output keeps more of the tail.
- **Fix.** Committed changes stay visible to the progress guard, the review and the run diff.
- **Honest benchmarks.** The README now leads with what holds across runs: solves are a tie with Claude Code and OpenCode, at a fraction of the memory and below Claude Code's cost.

## Uninstall

```bash
karox uninstall
```

If KaroX no longer starts:

```powershell
irm https://raw.githubusercontent.com/kar0777/KaroX/main/uninstall.ps1 | iex
```

```bash
curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/uninstall.sh | sh
```
