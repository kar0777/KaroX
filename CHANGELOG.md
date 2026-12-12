# Changelog

## [6.0.0b7] — December 2026

Seventh beta: KaroX and ChatGPT's direct mode use websites and Windows desktop apps.

### Added

- `browser`: the agent, and ChatGPT through the bridge's direct mode, use websites like a person: open pages, click, type, choose, scroll, tabs, dialogs, uploads, screenshots. It drives the installed Chrome or Edge over the DevTools protocol with KaroX's own profile (logins persist), with no new dependency. Pages are read as compact text with element refs (about 1,500 tokens for a long page), an action returns only what changed, and other sites' frames such as cookie banners are read in place. `action=show` hands the window to the user for logins, CAPTCHAs and payments; a click or key press that may spend money is asked first, and so is running JavaScript on a site (once per site). Only web pages and files the tools may read can be opened. In ChatGPT's direct mode a confirmation passes exactly the request the user was shown, once.
- `desktop` (Windows): the agent and ChatGPT's direct mode use desktop apps. A window is read through UI Automation as compact text with control refs (tens of milliseconds, a few hundred to 1,500 tokens; terminals and documents show their visible text), and clicks, typing, keys, list choices and scrolling go through the controls' own automation patterns or messages to that window: the user's pointer, keyboard and foreground window are never taken. Screenshots map clicks to the right pixel on scaled displays. Controlling a window is asked once per window. No new dependency.

### Security

- Anything that may spend money is asked first wherever it can happen: a click (also at screen coordinates, on a price label inside a button), Enter or Ctrl+Enter in a field whose form has a "Place order" button, OK on a dialog that asks to pay, and choosing a "Subscribe" option. Uploads name the site of the frame that receives the file; JavaScript runs only on the site the user allowed. A `file:` address on a network share is refused (Windows would send the user's login to that host), and a tab that leaves the allowed files is closed. Page helpers run in an isolated world, so a page cannot fake what KaroX reads.
- In direct mode a confirmation is used once even when two calls arrive together; `--no-screenshot` also turns off pictures of desktop windows, which never copy other windows on top of them.

### Fixed

- A Store app that Windows has suspended in the background shows only its frame: the agent is told so, and after a few seconds actions on it are refused with the reason instead of waiting and clicking in vain.
- A click at a point presses the button there its own way: WinForms ignored a posted click where another window covered it.

## [6.0.0b6] — December 2026

Sixth beta: a reply the provider cut off is no longer silent.

### Added

- An answer that was likely cut off gets a dim hint below it saying "continue" gets the rest: when the server itself flags the reply as broken (ReformBoss `response_error.format_error`), or when the answer ends inside an unclosed code block. Some gateways end a reply early and still report a normal finish. Prose is not guessed at: a cut word and a terse ending look the same.
- What the server says about how a reply ended (fields such as `response_error`, `native_finish_reason`, a renamed finish reason) is kept in the session's usage record, so a cut-off reply can be diagnosed later; a reply the server aborts names those fields in its error.

## [6.0.0b5] — December 2026

Fifth beta: slow commands no longer freeze the chat.

### Changed

- Slow commands no longer freeze the chat in silence. `/update` (and `/update check`) and starting `/bridge` run beside the chat: a line above the input shows what is happening with a spinner and the time, you can keep talking to the model, and the outcome is written when it is done (never in the middle of an answer). Fetching a provider's model list, installing and signing in to Tailscale and stopping the bridge show on the same line; a message typed meanwhile shows as "1 queued", and Esc takes it back.

### Fixed

- Quitting right after `/update` stops the update at once (it used to be able to run the whole clone and pip first), and quitting while a `/bridge` never comes up stops it instead of waiting out its two-minute start timeout.
- The Windows installer stops before changing anything while KaroX runs (it used to replace part of the files and then fail).
- In inline mode, lines from background work no longer write through the line being typed.

## [6.0.0b4] — December 2026

Fourth beta: a first start without an API key, through `/bridge`.

### Added

- First start without an API key: the setup lists "No API key: use ChatGPT or Claude in the browser". The chat opens with `/bridge` typed in; a task or a model command before a model exists says how to add one, and `/setup` makes its choice the chat's model.
- The first setup opens with a short welcome, says where each provider's key comes from, and has an "Ollama on this computer" entry; a saved server on this computer is not asked for a key again.

### Fixed

- Leaving the first-start setup with Esc no longer closes KaroX with exit code 2: the chat opens without a model (Ctrl+D still quits).
- `karox uninstall`, `karox update`, `--version` and `--help` work with a broken config.toml, also one that Windows PowerShell 5 saved as UTF-16.
- A direct `/bridge` (ChatGPT's model runs the tools) no longer passes the chat model's API key to its process; only the agent bridge, which talks to that model, gets it.
- A `--resume` that finds nothing is said once; the chat then starts a new session instead of failing again on the next command.

## [6.0.0b3] — December 2026

Third beta: one-line install and uninstall, a guided `/bridge`, and sturdier tool calls.

### Added

- One-line install: `irm https://raw.githubusercontent.com/kar0777/KaroX/main/install.ps1 | iex` (Windows) or `curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/install.sh | sh` (macOS, Linux). It installs uv when it is missing (uv brings Python 3.12+), then the newest release, and says what to type next. The same line updates.
- `karox uninstall` (and `uninstall.ps1` / `uninstall.sh` for a KaroX that no longer starts): removes the program, older venv installs with their launchers, and the data folder; it lists everything, stops a running KaroX or `/bridge`, and asks once (`--keep-data`, `--yes`).
- `/bridge` without Tailscale offers to install it (winget on Windows, Homebrew on macOS; Linux gets the commands), then to sign in, opening the login link, and points to the one DNS setting that may be left.
- Tool calls that a host leaves in the reply text instead of parsing them (DeepSeek DSML, DeepSeek tool tokens, `<tool_call>` tags of Qwen, Hermes and GLM) are recovered as real calls; before, the agent took them for its final answer and stopped.

### Changed

- The README quickstart is "type `karox`": the chat asks for the provider, the model and the key. The welcome line mentions `/bridge`.
- Benchmark claims in the README are the ones that hold across runs: a tie on solves, much less memory, lower cost than Claude Code.
- `todo_write` answers in one line; shell output keeps 12k characters inline with more of the tail; the spill notice names long lines.

### Fixed

- Changes the agent committed stay visible to the progress guard, the review and the run diff.

## [6.0.0b2] — December 2026

Second beta: chat polish, effort that knows your model, and a calmer agent loop.

### Added

- Built-in reasoning-effort levels for every major model family (OpenAI, Claude, Gemini, DeepSeek, Grok, Mistral, Qwen, Kimi, GLM, MiniMax, OpenRouter, Ollama). `/effort` lists the active model's levels; a level the model lacks maps to the nearest one and the chat says so (for example `medium -> high` on DeepSeek). The same validation applies to `karox run --effort`; per-model overrides live in `config.toml`.
- The current effort is shown next to the model in the status line and stays visible in narrow terminals.
- The chat scrollbar can be dragged with the mouse; clicking the track pages up or down.

### Fixed

- Word-aware wrapping in the chat: words, Cyrillic text and paths no longer break mid-word; wide characters are measured correctly; copying wrapped text keeps its spaces.
- Markdown tables wrap text inside cells instead of cutting it with an ellipsis.
- The collapsed tool line shows the last meaningful output line instead of `}` or `COMMIT;`; notices are no longer truncated.
- The slash-command menu comes back after typing a filter and deleting it; Esc no longer lets a late completion reopen it.
- The progress guard no longer fires during long read-only audits that keep reading new files, and its wrap-up notice no longer asks for edits; endless analysis is still caught by a higher ceiling, and failed commands do not count as progress.
- The terminal's mouse reporting is switched off on any chat exit, and the reason an exit happened is logged to `<KAROX_HOME>/logs/chat-exit.log`.

## [6.0.0b1] — December 2026

First beta of KaroX 6.

### Added

- One agent core shared by three surfaces: `karox run` for headless tasks with a JSON-lines event stream, `karox chat` for interactive terminal work, and `karox mcp` for MCP clients over stdio or HTTP.
- Providers: OpenAI-compatible chat, OpenAI Responses, Anthropic and Gemini, including OpenAI-compatible endpoints such as DeepSeek, GLM and local Ollama.
- MCP in both directions: KaroX as an MCP server, and external MCP servers as tools inside the agent.
- Remote MCP use from ChatGPT, Claude and other web clients through the built-in Tailscale tunnel, including direct mode.
- Interactive sessions with streaming answers, resume, fork, diff view, undo/redo, file input and image input.
- Safety controls for destructive commands, root confinement for MCP runs and secret masking in MCP output.
- Cross-platform support for Windows, Linux and macOS.

### Changed

- `karox` is the terminal command. The retired `karox6` command is no longer installed; the Python package remains `karox6`, and `python -m karox6` continues to work.

### Status

Beta quality: the headless API agent is the strongest part; the MCP bridge and TUI are still maturing. Behavior and configuration may change before the stable release.

### Evaluation

Early benchmark results on the `speed15` task set are documented in [docs/benchmarks.md](docs/benchmarks.md). They come from 15 tasks with one attempt per task per CLI and should be read with that caveat.
